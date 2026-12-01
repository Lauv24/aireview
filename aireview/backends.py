"""Model backends. All of them have a free option:

- gemini : Google AI Studio free tier, set GEMINI_API_KEY (best quality for free)
- ollama : runs a model on your own machine, no key needed (https://ollama.com)
- groq   : Groq free tier, set GROQ_API_KEY
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request


class BackendError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


_STATE_LOCK = threading.Lock()  # guards model/chain switching when files are reviewed in parallel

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
        except (ConnectionError, http.client.HTTPException) as e:
            # dropped/reset connections and malformed replies: a normal failure, so chains can move on
            raise BackendError(f"Connection to {short_url} failed: {e.__class__.__name__}: {e}", 503) from e
        except json.JSONDecodeError as e:
            raise BackendError(f"{short_url} did not return JSON", 502) from e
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


class OpenAICompatBackend(Backend):
    """Any server that speaks the OpenAI chat-completions API: OmniRoute, OpenRouter,
    LM Studio, vLLM ... Set OPENAI_BASE_URL (e.g. http://localhost:20128/v1) and,
    if the server needs one, OPENAI_API_KEY."""

    name = "openai"
    default_model = "auto"
    url_env = "OPENAI_BASE_URL"
    default_url: str | None = None
    key_env = "OPENAI_API_KEY"
    key_required = False
    key_help = ""
    json_mode = False           # not every routed model supports response_format
    not_running_help = ""

    def base_url(self) -> str:
        url = (os.environ.get(self.url_env) or self.default_url or "").rstrip("/")
        if not url:
            raise BackendError(f"{self.url_env} is not set (e.g. http://localhost:20128/v1)")
        return url

    def _headers(self) -> dict:
        key = os.environ.get(self.key_env)
        if not key and self.key_required:
            raise BackendError(f"{self.key_env} is not set. {self.key_help}".strip())
        return {"Authorization": f"Bearer {key}"} if key else {}

    def complete(self, system: str, user: str) -> str:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": 0.1,
        }
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            out = _post_json(f"{self.base_url()}/chat/completions", body,
                             headers=self._headers(), timeout=self.timeout or 120)
        except BackendError as e:
            if "Could not reach" in str(e) and self.not_running_help:
                raise BackendError(f"{e}\n{self.not_running_help}", e.status) from e
            raise
        try:
            return out["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise BackendError(f"Unexpected response from {self.name}: {json.dumps(out)[:300]}") from e

    def check(self) -> str:
        url = self.base_url()
        req = urllib.request.Request(f"{url}/models", headers={"User-Agent": "aireview", **self._headers()})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                models = json.loads(resp.read().decode("utf-8")).get("data", [])
        except urllib.error.HTTPError as e:
            raise BackendError(f"{url} answered HTTP {e.code}; check {self.key_env}") from e
        except Exception as e:
            raise BackendError(f"{url} not reachable ({e}). {self.not_running_help}".strip()) from e
        return f"{url} up, {len(models)} model(s) available, using '{self.model}'"


class FreeLLMAPIBackend(OpenAICompatBackend):
    """FreeLLMAPI (https://github.com/tashfeenahmed/freellmapi): pools the free tiers of many
    providers behind one local address and switches provider when one runs out."""

    name = "freellmapi"
    default_model = "auto"
    url_env = "FREELLMAPI_URL"
    default_url = "http://localhost:3001/v1"   # the server / Docker install
    key_env = "FREELLMAPI_KEY"
    key_required = True
    key_help = "In the FreeLLMAPI dashboard click 'Copy API key', then: setx FREELLMAPI_KEY \"<key>\""
    not_running_help = "Is FreeLLMAPI running? Start the desktop app (it lives in the system tray)."

    def base_url(self) -> str:
        """$FREELLMAPI_URL, else the desktop app's port from its config file, else :3001."""
        if os.environ.get(self.url_env):
            return super().base_url()
        port = _desktop_port()
        return f"http://127.0.0.1:{port}/v1" if port else self.default_url


class OmniRouteBackend(OpenAICompatBackend):
    """OmniRoute (https://github.com/cheaper-inference/OmniRoute): another local router for
    free providers, with built-in prompt compression."""

    name = "omniroute"
    default_model = "auto/best-coding"   # OmniRoute's coding route across your connected providers
    url_env = "OMNIROUTE_URL"
    default_url = "http://127.0.0.1:20128/v1"
    key_env = "OMNIROUTE_API_KEY"   # the same variable OmniRoute's own CLI reads
    key_required = True
    key_help = "Create one in the OmniRoute dashboard (Endpoints), then: setx OMNIROUTE_API_KEY \"<key>\""
    not_running_help = "Is OmniRoute running? Start it with: omniroute"


def _desktop_port() -> int | None:
    """The FreeLLMAPI desktop app stores its port in its config.json (31415 by default)."""
    candidates = [
        os.path.join(os.environ.get("APPDATA", ""), "FreeLLMAPI", "config.json"),
        os.path.expanduser("~/Library/Application Support/FreeLLMAPI/config.json"),
        os.path.expanduser("~/.config/FreeLLMAPI/config.json"),
    ]
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as fh:
                port = json.load(fh).get("port")
            if isinstance(port, int):
                return port
        except (OSError, ValueError, AttributeError):
            continue
    return None


class GroqBackend(OpenAICompatBackend):
    name = "groq"
    default_model = "llama-3.3-70b-versatile"
    url_env = "GROQ_BASE_URL"
    default_url = "https://api.groq.com/openai/v1"
    key_env = "GROQ_API_KEY"
    key_required = True
    key_help = "Get a free key at https://console.groq.com/keys"
    json_mode = True

    def check(self) -> str:
        self._headers()
        return f"GROQ_API_KEY set, model {self.model}"


class GeminiBackend(Backend):
    """Google Gemini. Without --model it walks a ranked chain of free-tier models:
    the newest Flash first, stepping down whenever a model is busy, rate-limited
    or retired, and remembering the first one that works for the rest of the run."""

    name = "gemini"
    # Best first. Pro / Gemini 4 models have no free quota, so they are not in the chain.
    # The Flash-Lite models are a separate backend ("gemini-lite"): the benchmark showed they
    # miss bugs the full models and the free routers catch, so they are tried last.
    FREE_CHAIN = (
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-3.5-flash",
        "gemini-flash-latest",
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
        chain = list(self.chain)  # snapshot: other threads may shorten self.chain meanwhile
        for i, model in enumerate(chain):
            is_last = i == len(chain) - 1
            try:
                # With fallbacks left, retry once quickly and give up on a hung model sooner;
                # the last model in the chain gets full patience.
                if is_last:
                    reply = self._call(model, system, user, RETRY_WAITS, timeout=self.timeout or 90)
                else:
                    reply = self._call(model, system, user, (3,), timeout=self.timeout or 60)
            except BackendError as e:
                if e.status in self.FALLBACK_STATUS and not is_last:
                    _log(f"{model} unavailable (HTTP {e.status}), trying {chain[i + 1]} ...")
                    last = e
                    continue
                raise
            with _STATE_LOCK:
                # stick with the model that worked for the remaining chunks (only ever step down)
                if model in self.chain and self.chain.index(model) > 0:
                    self.chain = self.chain[self.chain.index(model):]
                self.model = model
            return reply
        raise last or BackendError("no Gemini model available")

    def check(self) -> str:
        self._key()
        return f"GEMINI_API_KEY set, models: {' -> '.join(self.chain)}"


class GeminiLiteBackend(GeminiBackend):
    """Gemini Flash-Lite models: fast and usually available, but they catch fewer bugs.
    Used as the last resort in the default chain."""

    name = "gemini-lite"
    FREE_CHAIN = ("gemini-3.5-flash-lite", "gemini-flash-lite-latest")
    default_model = FREE_CHAIN[0]


class ChainBackend(Backend):
    """Several backends in order, e.g. "gemini,freellmapi": when one fails (busy, out of
    quota, not running, no key), the next one takes over, and it stays on the one that worked."""

    def __init__(self, backends: list[Backend]):
        self.backends = backends
        self.active = 0
        self._timeout: float | None = None

    @property
    def name(self) -> str:  # type: ignore[override]
        return self.backends[self.active].name

    @property
    def model(self) -> str:  # type: ignore[override]
        return self.backends[self.active].model

    @property
    def timeout(self) -> float | None:  # type: ignore[override]
        return self._timeout

    @timeout.setter
    def timeout(self, value: float | None) -> None:
        self._timeout = value
        for b in self.backends:
            b.timeout = value

    def complete(self, system: str, user: str) -> str:
        for i in range(self.active, len(self.backends)):
            b = self.backends[i]
            try:
                reply = b.complete(system, user)
            except BackendError as e:
                if i == len(self.backends) - 1:
                    raise
                reason = str(e).splitlines()[0][:120]
                _log(f"{b.name} failed ({reason}); switching to {self.backends[i + 1].name} ...")
                continue
            with _STATE_LOCK:
                self.active = max(self.active, i)  # only ever step down the chain
            return reply
        raise AssertionError("unreachable")

    def check(self) -> str:
        return " -> ".join(b.name for b in self.backends)


BACKENDS = {b.name: b for b in (GeminiBackend, GeminiLiteBackend, FreeLLMAPIBackend, OmniRouteBackend,
                                OllamaBackend, GroqBackend, OpenAICompatBackend)}


def default_backend() -> str:
    """$AIREVIEW_BACKEND if set; else every keyed free backend as a fallback chain:
    gemini -> freellmapi -> omniroute -> gemini-lite; else local Ollama."""
    env = os.environ.get("AIREVIEW_BACKEND")
    if env:
        return env
    has_gemini = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    chain = []
    if has_gemini:
        chain.append("gemini")
    if os.environ.get("FREELLMAPI_KEY"):
        chain.append("freellmapi")
    if os.environ.get("OMNIROUTE_API_KEY"):
        chain.append("omniroute")
    if has_gemini:
        chain.append("gemini-lite")
    return ",".join(chain) or "ollama"


def make_backend(name: str, model: str | None = None) -> Backend:
    """A backend by name, or a fallback chain like "gemini,freellmapi".
    In a chain, `model` applies to the first backend only."""
    names = [n.strip() for n in name.split(",") if n.strip()]
    unknown = [n for n in names if n not in BACKENDS]
    if not names or unknown:
        raise BackendError(f"Unknown backend '{', '.join(unknown) or name}'. "
                           f"Choose from: {', '.join(BACKENDS)} (or several, comma-separated)")
    if len(names) == 1:
        return BACKENDS[names[0]](model)
    return ChainBackend([BACKENDS[n](model if i == 0 else None) for i, n in enumerate(names)])
