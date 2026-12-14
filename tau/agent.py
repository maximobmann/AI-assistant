"""The brain: scan -> let the model judge and explain -> create proposals -> apply on approval."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from . import actions, scanners
from .llm import LLMError, Ollama
from .store import Store

SYSTEM = """You are Tau, a careful assistant that looks after the user's Linux PC (Fedora).
You receive findings from read-only system checks, plus a numbered list of candidate fixes.
Rules:
- You can ONLY recommend fixes from the candidate list, by number. Never invent commands.
- Recommend a fix only when its finding is a real problem (severity warn or crit), or the fix
  is low risk and clearly worthwhile. Fewer, better recommendations beat many.
- For each recommendation give one plain-English sentence on why.
- In "tips", give at most 3 short manual suggestions for things with no candidate fix
  (e.g. a noisy error in the logs, a slow boot service, old downloads). Say what to check, concretely.
- "summary" is 2-4 sentences: overall health first, then the most important item.
Be concise and concrete. Don't pad."""

ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "recommendations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"candidate": {"type": "integer"}, "reason": {"type": "string"}},
                "required": ["candidate", "reason"],
            },
        },
        "tips": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "recommendations", "tips"],
}

CHAT_SYSTEM = """You are Tau, a helpful assistant that runs locally on the user's Linux PC.
You can see the latest system check results below. Answer questions about the PC using them,
and explain things plainly. You cannot run commands yourself: if a fix is needed, point the user
to the pending fixes (/fixes) or tell them the exact command to run themselves, and warn them
about anything risky. If the data doesn't answer the question, say so."""


@dataclass
class Report:
    summary: str
    findings: list[scanners.Finding]
    new_proposals: list[dict] = field(default_factory=list)
    tips: list[str] = field(default_factory=list)
    used_llm: bool = True
    created: float = field(default_factory=time.time)


def _candidates(findings: list[scanners.Finding]) -> list[tuple[scanners.Finding, dict]]:
    out = []
    for f in findings:
        for c in f.candidates:
            try:
                a = actions.get(c["action"])
                a.validate(c["params"])
            except actions.ActionError:
                continue  # a scanner bug must never turn into an action
            out.append((f, c))
    return out


def analyze(findings: list[scanners.Finding], llm: Ollama | None, store: Store) -> Report:
    cands = _candidates(findings)
    cand_text = "\n".join(
        f"{i}. [{actions.get(c['action']).risk} risk] {actions.get(c['action']).title}"
        f" -> fixes '{f.title}' ({f.severity})"
        for i, (f, c) in enumerate(cands, 1)
    ) or "(none)"
    findings_text = json.dumps(
        [{"severity": f.severity, "title": f.title, "detail": f.detail[:600]} for f in findings],
        indent=1)

    picks: list[tuple[int, str]] = []
    tips: list[str] = []
    used_llm = llm is not None
    summary = ""
    if llm is not None:
        try:
            res = llm.chat_json([
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Findings:\n{findings_text}\n\nCandidate fixes:\n{cand_text}"},
            ], ANALYSIS_SCHEMA)
            summary = str(res.get("summary", "")).strip()
            tips = [str(t).strip() for t in res.get("tips", []) if str(t).strip()][:3]
            for r in res.get("recommendations", []):
                n = r.get("candidate")
                if isinstance(n, int) and 1 <= n <= len(cands):
                    picks.append((n, str(r.get("reason", "")).strip()))
        except LLMError as e:
            used_llm = False
            summary = f"(Model unavailable: {e}. Using built-in rules.)\n"
    if not used_llm:
        # Rule fallback: recommend fixes for every warn/crit finding.
        picks = [(i, f.title) for i, (f, _) in enumerate(cands, 1) if f.severity in ("warn", "crit")]
        problems = [f.title for f in findings if f.severity in ("warn", "crit")]
        summary += ("Problems found: " + "; ".join(problems)) if problems else "Everything looks healthy."

    new = []
    seen = set()
    for n, reason in picks:
        if n in seen:
            continue
        seen.add(n)
        f, c = cands[n - 1]
        if store.recently_denied(c["action"], c["params"]):
            continue  # you said no recently; don't nag
        pid = store.add_proposal(f.key, c["action"], c["params"], reason or f.title)
        if pid:
            new.append(store.get(pid))

    store.expire_stale({f.key for f in findings})
    store.add_scan([f.to_dict() for f in findings], summary)
    return Report(summary, findings, new, tips, used_llm)


def check(cfg: dict, llm: Ollama | None, store: Store, skip: set[str] | None = None) -> Report:
    return analyze(scanners.scan_all(cfg["thresholds"], skip), llm, store)


def apply(store: Store, pid: int, cfg: dict, interactive: bool = False) -> tuple[bool, str]:
    p = store.claim(pid)
    if not p:
        existing = store.get(pid)
        return False, f"Fix #{pid} is {existing['status']}" if existing else f"No fix #{pid}"
    ok, out = actions.execute(p["action"], p["params"], interactive=interactive,
                              dry_run=cfg["safety"].get("dry_run", False))
    if not ok and "needs your password" in out:
        store.finish(pid, "pending", "")  # put it back so it can be run from a terminal
        return False, out.replace("<id>", str(pid))
    store.finish(pid, "done" if ok else "failed", out)
    return ok, out


def deny(store: Store, pid: int) -> str:
    p = store.claim(pid)
    if not p:
        return f"Fix #{pid} isn't pending"
    store.finish(pid, "denied")
    return f"Skipped fix #{pid}. I won't suggest it again for a week."


def auto_apply(store: Store, cfg: dict, proposals: list[dict]) -> list[tuple[dict, bool, str]]:
    """Run fixes the user pre-approved by action id in safety.auto_approve."""
    allowed = set(cfg["safety"].get("auto_approve", []))
    done = []
    for p in proposals:
        if p["action"] in allowed:
            ok, out = apply(store, p["id"], cfg)
            done.append((p, ok, out))
    return done


def describe_proposal(p: dict) -> str:
    a = actions.get(p["action"])
    return f"#{p['id']} {a.title} [{a.risk} risk]\n   why: {p['reason']}\n   runs: {a.describe(p['params'])}"


def render(report: Report, pending: list[dict], markdown: bool = False) -> str:
    h = "## " if markdown else ""
    lines = [f"{h}Tau PC check — {time.strftime('%a %d %b %H:%M', time.localtime(report.created))}",
             "", report.summary, ""]
    problems = [f for f in report.findings if f.severity in ("warn", "crit")]
    if problems:
        lines.append(f"{h}Problems")
        lines += [f"- {'🔴' if f.severity == 'crit' else '🟠'} {f.title}" for f in problems]
        lines.append("")
    if pending:
        lines.append(f"{h}Suggested fixes (waiting for your OK)")
        lines += [describe_proposal(p) for p in pending]
        lines.append("")
    if report.tips:
        lines.append(f"{h}Worth a look")
        lines += [f"- {t}" for t in report.tips]
        lines.append("")
    if markdown:
        info = [f for f in report.findings if f.severity == "info"]
        if info:
            lines.append(f"{h}Everything else")
            lines += [f"- {f.title}" for f in info]
    return "\n".join(lines).strip()


def chat(llm: Ollama, store: Store, history: list[dict], message: str) -> str:
    scan = store.last_scan()
    context = "No system check has run yet."
    if scan:
        age = (time.time() - scan["created"]) / 3600
        context = (f"Latest check ({age:.1f} hours ago). Summary: {scan['summary']}\n"
                   + json.dumps([{k: f[k] for k in ("severity", "title", "detail")}
                                 for f in scan["findings"]], indent=1)[:6000])
    pending = "\n".join(describe_proposal(p) for p in store.pending()) or "none"
    msgs = [{"role": "system", "content": f"{CHAT_SYSTEM}\n\n{context}\n\nPending fixes:\n{pending}"}]
    msgs += history[-10:] + [{"role": "user", "content": message}]
    reply = llm.chat(msgs, temperature=0.5)
    history += [{"role": "user", "content": message}, {"role": "assistant", "content": reply}]
    del history[:-20]
    return reply
