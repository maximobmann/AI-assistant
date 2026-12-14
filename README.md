# Tau: a local AI that looks after your PC

Tau runs on your own machine using a local model in [Ollama](https://ollama.com). It checks
your PC on a schedule, explains what it finds in plain English, and suggests fixes. You approve
each fix from your phone (Telegram) or the terminal. Nothing leaves your computer except the
messages you choose to send to your phone.

```
 read-only checks ──► local model (Qwen) ──► suggested fixes ──► you tap ✅ ──► fix runs
 (disk, logs, updates,   judges & explains     from a fixed list      (phone or
  services, temps…)      in plain English      of safe actions         terminal)
```

## Always on

Once installed, Tau runs all the time: he starts at boot, restarts himself if he crashes,
and keeps going when you're logged out. While he's on he:

- **watches every 10 minutes** (disk, RAM, temperatures, failed services, battery). This is
  quick and doesn't use the model. Anything new that goes wrong, he messages you right away
  and runs a full check to suggest a fix.
- **runs a full check every 2 hours** with the model (updates, logs, caches, boot, everything).
- **sends a morning brief** at 08:00.

You hear about each problem once, not every 10 minutes. If it goes away and comes back,
you hear about it again.

Turn him off and on whenever you like. The setting is saved, so it survives reboots:

| Terminal | Phone |
|---|---|
| `tau off` | `/off` |
| `tau on` | `/on` |
| `tau status` | `/status` |

When he's off he does no checks and sends no alerts, but he still answers if you message him
(so `/on` works). Change the timing under `[schedule]` in `~/.config/tau/config.toml`.

## Why the model can't run commands

A small local model is good at reading and explaining, but not reliable enough to hold a root
shell. So Tau is split in three:

1. **Scanners** (`tau/scanners.py`) are plain Python and only read.
2. **The model** reads their findings and may only *recommend* fixes from
   `tau/actions.py`, by number. The fix's details (like which service to restart) come from
   the scanner, never from the model, and are validated again before running.
3. **You** approve. Nothing runs on its own unless you list that fix type in
   `safety.auto_approve`.

## What it checks

| Check | Possible fix |
|---|---|
| Disk space on `/` and `/home` | (explains what to clear) |
| `~/.cache` size | delete cache files unused for 14 days |
| Trash size | empty trash |
| Old files in `~/Downloads` | none, it only lists them: your files are your call |
| Journal size, errors since boot (grouped) | shrink logs to 500 MB |
| Failed systemd services (system + user) | restart that service |
| dnf + Flatpak updates, dnf cache | upgrade, update, remove unused runtimes, clean cache |
| RAM / swap, top memory users | (explains) |
| Temperatures (hwmon) | (explains) |
| Battery health | (explains) |
| Boot time + slowest services | (explains) |

## Install (Fedora)

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

```bash
git clone https://github.com/maximobmann/AI-assistant && cd AI-assistant
```

```bash
./install.sh
```

Then:

```bash
tau doctor
```

```bash
tau check
```

On the laptop, `qwen3:8b` is the right size. On a desktop with a 16 GB GPU (like a 9070 XT)
use `qwen3:14b`: run `TAU_MODEL=qwen3:14b ./install.sh`, or change `model` in
`~/.config/tau/config.toml`. AMD GPUs work with Ollama through ROCm.

## Commands

| Command | What it does |
|---|---|
| `tau check` | Full check, model summary, suggested fixes |
| `tau check --no-llm` | Same, with built-in rules instead of the model |
| `tau scan` | Raw findings only |
| `tau fixes` | Fixes waiting for you |
| `tau apply 3` | Run fix #3 (prompts for your sudo password if needed) |
| `tau deny 3` | Skip fix #3 (not suggested again for a week) |
| `tau history` | What's been run or skipped |
| `tau chat` | Ask questions about your PC in the terminal |
| `tau on` / `tau off` | Turn Tau on (always watching) or off (paused) |
| `tau status` | On or off, is the service running, fixes waiting |
| `tau run` | The background service itself (systemd runs this for you) |

## Phone setup (Telegram)

1. In Telegram, message **@BotFather**, send `/newbot`, and copy the token.
2. Put it in `~/.config/tau/config.toml` under `[telegram]` and set `enabled = true`.
3. Send your new bot any message, then run `tau doctor`: it prints your `chat_id`. Put that
   in the config too. Tau ignores messages from every other chat.
4. Run `tau doctor` again. You should get "👋 Tau is connected" on your phone.
5. Restart the service so it picks up the new settings:

```bash
systemctl --user restart tau
```

From your phone: `/on`, `/off`, `/status`, `/check`, `/fixes`, `/history`, tap **✅ Do it** / **❌ Skip** on fixes, or
just ask things like "why is my fan loud?" You get a morning brief at `brief_time`, and a
message whenever Tau spots a new problem.

Privacy note: messages to your phone go through Telegram's servers, so summaries of your PC's
state (service names, error lines) pass through them. The model and all checks stay local. If
that matters to you, use ntfy with a self-hosted server instead (one-way alerts only).

## Letting fixes run from your phone

Fixes that need root (log cleanup, dnf) use `sudo -n` from the service, which fails unless you
allow those exact commands without a password. Without this, Tau tells you to run
`tau apply <id>` in a terminal. To allow them, run `sudo visudo -f /etc/sudoers.d/tau` and add
(replace `you` with your username):

```
you ALL=(root) NOPASSWD: /usr/bin/journalctl --vacuum-size=500M, /usr/bin/dnf clean packages, /usr/bin/dnf upgrade -y --refresh
```

Only list what you're comfortable with. Restarting system services and `dnf autoremove` are
best left to the terminal.

## Obsidian

Set `obsidian.vault_path` and each check is appended to
`<vault>/Tau/PC Reports/YYYY-MM-DD.md`.

## Adding a check or a fix

- A check is a function in `tau/scanners.py` that returns `Finding`s; add it to `SCANNERS`.
- A fix is an `Action` in `tau/actions.py` with a fixed command and a `validate` function.
  Attach it to a finding with `candidates=[{"action": "...", "params": {...}}]`.

Tests: `python3 -m unittest discover -s tests`
