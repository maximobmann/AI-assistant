# Tau

Tau is a local AI assistant that checks this Linux PC (Fedora), explains what it finds using a
local model in Ollama, and suggests fixes the user approves from Telegram or the terminal.
It runs all the time as a systemd user service until the user turns it off (`tau off`).
See README.md for the full user guide.

## Installing on the user's machine

Commands that need sudo prompt for a password, which you can't type. Ask the user to run
these themselves in a normal terminal if they aren't done yet (check first:
`command -v git pip3 ollama`, `systemctl is-active ollama`):

    sudo dnf install -y git python3-pip
    curl -fsSL https://ollama.com/install.sh | sh
    sudo systemctl enable --now ollama

Then you can run, from the repo root:

    ./install.sh        # pulls qwen3:8b (~5 GB, slow), installs `tau`, creates
                        # ~/.config/tau/config.toml, enables + starts the service
    tau doctor          # checks Ollama, model, Telegram
    tau check           # full check; first run is slow while the model loads

If `tau` isn't found, it's in ~/.local/bin (add it to PATH). Service logs:
`journalctl --user -u tau -f`. Restart after config changes: `systemctl --user restart tau`.

Telegram setup: the user gets a bot token from @BotFather. Have the user paste the token
into ~/.config/tau/config.toml themselves rather than into the chat. `tau doctor` prints the
chat_id once they have messaged the bot.

## Rules for changing Tau

- The model must never get a shell. It may only pick fixes from `tau/actions.py` by number,
  with parameters that come from a scanner (`tau/scanners.py`), never from the model.
- Scanners only read. Every new action needs a fixed command and a `validate` function.
- Nothing runs without approval unless its action id is in `safety.auto_approve`.
- Never add an action that deletes the user's own files (Downloads, Documents, etc.).
- Stdlib only, Python 3.11+. Tests: `python3 -m unittest discover -s tests`
