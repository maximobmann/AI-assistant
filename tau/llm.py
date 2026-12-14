"""Minimal Ollama client (stdlib only)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request


class LLMError(RuntimeError):
    pass


_THINK = re.compile(r"<think>.*?</think>", re.S)


class Ollama:
    def __init__(self, url: str, model: str, timeout: int = 300, think: bool | None = False):
        self.url = url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.think = think

    def _post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            raise LLMError(f"Ollama request failed: {e}") from e

    def chat(self, messages: list[dict], schema: dict | None = None, temperature: float = 0.2) -> str:
        body: dict = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": temperature},
        }
        if schema is not None:
            body["format"] = schema
        if self.think is not None:
            body["think"] = self.think
        data = self._post("/api/chat", body)
        try:
            content = data["message"]["content"]
        except (KeyError, TypeError) as e:
            raise LLMError(f"Unexpected Ollama response: {data!r:.200}") from e
        return _THINK.sub("", content).strip()

    def chat_json(self, messages: list[dict], schema: dict) -> dict:
        text = self.chat(messages, schema=schema, temperature=0)
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError(f"Model did not return valid JSON: {text[:200]}") from e

    def ping(self) -> list[str]:
        """Return the list of installed model names, or raise LLMError."""
        req = urllib.request.Request(self.url + "/api/tags")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return [m["name"] for m in json.load(r).get("models", [])]
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            raise LLMError(f"Cannot reach Ollama at {self.url}: {e}") from e


def from_config(cfg: dict) -> Ollama:
    o = cfg["ollama"]
    return Ollama(o["url"], o["model"], int(o.get("timeout", 300)), o.get("think", False))
