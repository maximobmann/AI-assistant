"""Phone messaging: Telegram (two-way, with Approve/Skip buttons) and ntfy (one-way)."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("tau.notify")


def _http(url: str, data: bytes | None = None, headers: dict | None = None, timeout: int = 30):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class Telegram:
    """Long-polls the Bot API, so nothing needs to be exposed to the internet."""

    def __init__(self, token: str, chat_id: int):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.chat_id = int(chat_id)
        self.offset = 0

    def _call(self, method: str, http_timeout: int = 30, **params) -> dict:
        body = json.dumps(params).encode()
        raw = _http(self.base + method, body, {"Content-Type": "application/json"}, http_timeout)
        data = json.loads(raw)
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data}")
        return data["result"]

    def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None) -> None:
        for i in range(0, len(text), 4000):  # Telegram's limit is 4096 chars
            params: dict = {"chat_id": self.chat_id, "text": text[i:i + 4000]}
            if buttons and i + 4000 >= len(text):
                params["reply_markup"] = {"inline_keyboard": [
                    [{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
            try:
                self._call("sendMessage", **params)
            except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
                log.warning("telegram send failed: %s", e)

    def answer_callback(self, cid: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", callback_query_id=cid, text=text)
        except (urllib.error.URLError, RuntimeError, TimeoutError):
            pass

    def updates(self, wait: int = 50) -> list[dict]:
        """Return new messages/button presses from YOUR chat only."""
        res = self._call("getUpdates", http_timeout=wait + 10, offset=self.offset, timeout=wait,
                         allowed_updates=["message", "callback_query"])
        out = []
        for u in res:
            self.offset = u["update_id"] + 1
            msg = u.get("message") or (u.get("callback_query") or {}).get("message") or {}
            if msg.get("chat", {}).get("id") != self.chat_id:
                log.warning("ignoring update from unknown chat %s", msg.get("chat", {}).get("id"))
                continue
            out.append(u)
        return out


class Ntfy:
    def __init__(self, url: str):
        self.url = url

    def send(self, text: str, title: str = "Tau") -> None:
        try:
            _http(self.url, text.encode(), {"Title": title}, 20)
        except (urllib.error.URLError, TimeoutError) as e:
            log.warning("ntfy send failed: %s", e)


class Notifier:
    """Sends to whichever channels are enabled."""

    def __init__(self, cfg: dict):
        t, n = cfg["telegram"], cfg["ntfy"]
        self.telegram = Telegram(t["token"], t["chat_id"]) if t.get("enabled") and t.get("token") else None
        self.ntfy = Ntfy(n["url"]) if n.get("enabled") and n.get("url") else None

    def send(self, text: str, buttons=None, title: str = "Tau") -> None:
        if self.telegram:
            self.telegram.send(text, buttons)
        if self.ntfy:
            self.ntfy.send(text, title)
        if not (self.telegram or self.ntfy):
            log.info("no phone channel configured:\n%s", text)


def proposal_buttons(pid: int) -> list[list[tuple[str, str]]]:
    return [[("✅ Do it", f"ok:{pid}"), ("❌ Skip", f"no:{pid}")]]


def chat_id_hint(token: str) -> str:
    """Helper for setup: show chat ids that have messaged the bot."""
    raw = _http(f"https://api.telegram.org/bot{token}/getUpdates?" + urllib.parse.urlencode({"timeout": 0}))
    ids = {(u.get("message") or {}).get("chat", {}).get("id") for u in json.loads(raw).get("result", [])}
    ids.discard(None)
    return ", ".join(map(str, ids)) or "none yet: send your bot a message first, then retry"
