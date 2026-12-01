"""Model backends. All of them have a free option:

- gemini : Google AI Studio free tier, set GEMINI_API_KEY (best quality for free)
- ollama : runs a model on your own machine, no key needed (https://ollama.com)
- groq   : Groq free tier, set GROQ_API_KEY
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request


class BackendError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


RETRY_STATUS = {429, 500, 502, 503, 504}  # rate limited or temporarily busy
RETRY_WAITS = (3, 8, 20)                  # seconds between attempts


def _log(msg: str) -> None:
    sys.stderr.write(f"  {msg}\n")


def _post_json(url: str, body: dict, headers: dict | None = None, timeout: float = 300,
               waits: tuple[float, ...] = RETRY_WAITS) -> dict:
    """POST JSON and return the decoded reply, retrying busy/rate-limited responses."""
    data = json.dumps(body).encode("utf-8")
    short_url = url.split("?")[0]
    for attempt in range(len(waits) + 1):
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "aireview", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in RETRY_STATUS and attempt < len(waits):
                retry_after = e.headers.get("Retry-After") if e.headers else None
                wait = float(retry_after) if retry_after and retry_after.isdigit() else waits[attempt]
                _log(f"server busy (HTTP {e.code}), retrying in {wait:g}s ...")
                time.sleep(wait)
                continue
            detail = e.read().decode("utf-8", "replace")[:500]
            raise BackendError(f"HTTP {e.code} from {short_url}: {detail}", e.code) from e
        except urllib.error.URLError as e:
            raise BackendError(f"Could not reach {short_url}: {e.reason}") from e
        except TimeoutError as e:
            raise BackendError(f"Request to {short_url} timed out after {timeout}s", 408) from e
    raise AssertionError("unreachable")


class Backend:
    name = "base"
    default_model = ""

    def __init__(self, model: str | None = None):
        self.model = model or self.default_model
        self.timeout: float | None = None  # seconds per request; None = backend default

    def complete(self, system: str, user: str) -> str:
        raise NotImplementedError

    def check(self) -> str:
        """Return a short status line, or raise BackendError."""
        return "ok"


class OllamaBackend(Backend):
    name = "ollama"
    default_model = "qwen2.5-coder:3b"

    def __init__(self, model: str | None = None):
        super().__init__(model)
        self.host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
        if not self.host.startswith("http"):
            self.host = "http://" + self.host

    def complete(self, system: str, user: str) -> str:
        try:
            out = _post_json(f"{self.host}/api/chat", {
                "model": self.model,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.1, "num_ctx": 8192},
            }, timeout=self.timeout or 300)
        except BackendError as e:
            if "Could not reach" in str(e):
                raise BackendError(f"{e}\nIs Ollama running? Install it from https://ollama.com, then run: ollama pull {self.model}") from e
            if "not found" in str(e):
                raise BackendError(f"Model '{self.model}' is not downloaded. Run: ollama pull {self.model}") from e
            raise
        return out.get("message", {}).get("content", "")

    def check(self) -> str:
        req = urllib.request.Request(f"{self.host}/api/tags")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                tags = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            raise BackendError(f"Ollama not reachable at {self.host} ({e}). Install from https://ollama.com") from e
        names = [m.get("name", "") for m in tags.get("models", [])]
        if not any(n == self.model or n.split(":")[0] == self.model for n in names):
            raise BackendError(f"Ollama is running but '{self.model}' is not downloaded. Run: ollama pull {self.model}")
        return f"Ollama at {self.host}, model {self.model} ready"


class GroqBackend(Backend):
    name = "groq"
    default_model = "llama-3.3-70b-versatile"
    url = "https://api.groq.com/openai/v1/chat/completions"

    def _key(self) -> str:
        key = os.environ.get("GROQ_API_KEY")
        if not key:
            raise BackendError("GROQ_API_KEY is not set. Get a free key at https://console.groq.com/keys")
        return key

    def complete(self, system: str, user: str) -> str:
        out = _post_json(self.url, {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
        }, headers={"Authorization": f"Bearer {self._key()}"}, timeout=self.timeout or 120)
        return out["choices"][0]["message"]["content"]

    def check(self) -> str:
        self._key()
        return f"GROQ_API_KEY set, model {self.model}"


class GeminiBackend(Backend):
    """Google Gemini. Without --model it walks a ranked chain of free-tier models:
    the newest Flash first, stepping down whenever a model is busy, rate-limited
    or retired, and remembering the first one that works for the rest of the run."""

    name = "gemini"
    # Best first. Pro / Gemini 4 models have no free quota, so they are not in the chain.
    FREE_CHAIN = (
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.5-flash",
        "gemini-flash-latest",
        "gemini-3.5-flash-lite",
        "gemini-flash-lite-latest",
    )
    default_model = FREE_CHAIN[0]
    FALLBACK_STATUS = {404, 408, 429, 500, 502, 503, 504}  # 408 = our own timeout

    def __init__(self, model: str | None = None):
        super().__init__(model)
        self.chain = [model] if model else list(self.FREE_CHAIN)

    def _key(self) -> str:
        key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise BackendError("GEMINI_API_KEY is not set. Get a free key at https://aistudio.google.com/apikey")
        return key

    def _call(self, model: str, system: str, user: str, waits, timeout: float = 90) -> str:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        out = _post_json(url, {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }, headers={"x-goog-api-key": self._key()}, timeout=timeout, waits=waits)
        try:
            return "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError) as e:
            raise BackendError(f"Unexpected Gemini response: {json.dumps(out)[:300]}") from e

    def complete(self, system: str, user: str) -> str:
        last: BackendError | None = None
        for i, model in enumerate(self.chain):
            is_last = i == len(self.chain) - 1
            try:
                # With fallbacks left, retry once quickly and give up on a hung model sooner;
                # the last model in the chain gets full patience.
                if is_last:
                    reply = self._call(model, system, user, RETRY_WAITS, timeout=self.timeout or 90)
                else:
                    reply = self._call(model, system, user, (3,), timeout=self.timeout or 60)
            except BackendError as e:
                if e.status in self.FALLBACK_STATUS and not is_last:
                    _log(f"{model} unavailable (HTTP {e.status}), trying {self.chain[i + 1]} ...")
                    last = e
                    continue
                raise
            if i:  # stick with the model that worked for the remaining chunks
                self.chain = self.chain[i:]
            self.model = model
            return reply
        raise last or BackendError("no Gemini model available")

    def check(self) -> str:
        self._key()
        return f"GEMINI_API_KEY set, models: {' -> '.join(self.chain)}"


BACKENDS = {b.name: b for b in (GeminiBackend, OllamaBackend, GroqBackend)}


def default_backend() -> str:
    """$AIREVIEW_BACKEND if set, else Gemini when a key exists, else local Ollama."""
    env = os.environ.get("AIREVIEW_BACKEND")
    if env:
        return env
    if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        return "gemini"
    return "ollama"


def make_backend(name: str, model: str | None = None) -> Backend:
    try:
        return BACKENDS[name](model)
    except KeyError:
        raise BackendError(f"Unknown backend '{name}'. Choose from: {', '.join(BACKENDS)}") from None
