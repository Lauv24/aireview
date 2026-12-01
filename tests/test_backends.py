import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from aireview.backends import (Backend, BackendError, ChainBackend, FreeLLMAPIBackend,
                               OpenAICompatBackend, default_backend, make_backend)


class FakeOpenAIServer(BaseHTTPRequestHandler):
    """Speaks just enough of the OpenAI API: /v1/models and /v1/chat/completions."""
    requests = []

    def log_message(self, *args):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        return self.headers.get("Authorization") == "Bearer freellmapi-test"

    def do_GET(self):
        if not self._authorized():
            return self._send(401, {"error": "bad key"})
        self._send(200, {"data": [{"id": "auto"}, {"id": "gemini-x"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self._authorized():
            return self._send(401, {"error": "bad key"})
        FakeOpenAIServer.requests.append(body)
        self._send(200, {"model": "groq/some-model",
                         "choices": [{"message": {"role": "assistant", "content": '{"findings": []}'}}]})


class OpenAICompatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeOpenAIServer)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/v1"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def env(self, **kw):
        return mock.patch.dict(os.environ, kw, clear=False)

    def test_freellmapi_round_trip(self):
        FakeOpenAIServer.requests.clear()
        with self.env(FREELLMAPI_URL=self.url, FREELLMAPI_KEY="freellmapi-test"):
            b = FreeLLMAPIBackend()
            self.assertEqual(b.complete("sys", "user"), '{"findings": []}')
            self.assertIn("2 model(s) available", b.check())
        req = FakeOpenAIServer.requests[0]
        self.assertEqual(req["model"], "auto")
        self.assertEqual([m["role"] for m in req["messages"]], ["system", "user"])
        self.assertNotIn("response_format", req)  # routed models may not support it

    def test_missing_key_and_bad_key(self):
        with self.env(FREELLMAPI_URL=self.url, FREELLMAPI_KEY=""):
            with self.assertRaisesRegex(BackendError, "FREELLMAPI_KEY is not set"):
                FreeLLMAPIBackend().complete("s", "u")
        with self.env(FREELLMAPI_URL=self.url, FREELLMAPI_KEY="wrong"):
            with self.assertRaisesRegex(BackendError, "HTTP 401"):
                FreeLLMAPIBackend().complete("s", "u")

    def test_not_running_message(self):
        with self.env(FREELLMAPI_URL="http://127.0.0.1:9/v1", FREELLMAPI_KEY="freellmapi-test"):
            with self.assertRaisesRegex(BackendError, "Is FreeLLMAPI running"):
                FreeLLMAPIBackend().complete("s", "u")

    def test_desktop_port_is_detected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as appdata:
            os.makedirs(os.path.join(appdata, "FreeLLMAPI"))
            with open(os.path.join(appdata, "FreeLLMAPI", "config.json"), "w") as fh:
                json.dump({"port": 31415}, fh)
            with self.env(APPDATA=appdata, FREELLMAPI_URL=""):
                self.assertEqual(FreeLLMAPIBackend().base_url(), "http://127.0.0.1:31415/v1")
            with self.env(APPDATA=appdata, FREELLMAPI_URL="http://example:9/v1"):
                self.assertEqual(FreeLLMAPIBackend().base_url(), "http://example:9/v1")

    def test_generic_openai_needs_url(self):
        with self.env(OPENAI_BASE_URL=""):
            with self.assertRaisesRegex(BackendError, "OPENAI_BASE_URL is not set"):
                OpenAICompatBackend().complete("s", "u")


class Scripted(Backend):
    def __init__(self, name, outcome):
        super().__init__("m-" + name)
        self.name = name
        self.outcome = outcome
        self.calls = 0

    def complete(self, system, user):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class ChainTests(unittest.TestCase):
    def test_falls_through_and_sticks(self):
        a = Scripted("gemini", BackendError("HTTP 503 busy", 503))
        b = Scripted("freellmapi", "ok")
        chain = ChainBackend([a, b])
        self.assertEqual(chain.complete("s", "u"), "ok")
        self.assertEqual((chain.name, chain.model), ("freellmapi", "m-freellmapi"))
        chain.complete("s", "u")
        self.assertEqual((a.calls, b.calls), (1, 2))  # didn't go back to the failing one

    def test_last_error_is_raised(self):
        chain = ChainBackend([Scripted("a", BackendError("x")), Scripted("b", BackendError("final"))])
        with self.assertRaisesRegex(BackendError, "final"):
            chain.complete("s", "u")

    def test_timeout_propagates(self):
        a, b = Scripted("a", "ok"), Scripted("b", "ok")
        chain = ChainBackend([a, b])
        chain.timeout = 42
        self.assertEqual((a.timeout, b.timeout), (42, 42))

    def test_make_backend_parsing(self):
        chain = make_backend("gemini, freellmapi", "gemini-3.5-flash")
        self.assertIsInstance(chain, ChainBackend)
        self.assertEqual([x.name for x in chain.backends], ["gemini", "freellmapi"])
        self.assertEqual(chain.backends[0].model, "gemini-3.5-flash")
        self.assertEqual(chain.backends[1].model, "auto")
        with self.assertRaisesRegex(BackendError, "Unknown backend 'nope'"):
            make_backend("gemini,nope")

    def test_default_backend_from_keys(self):
        cases = [
            ({"GEMINI_API_KEY": "k", "FREELLMAPI_KEY": "f", "OMNIROUTE_API_KEY": "o"},
             "gemini,freellmapi,omniroute,gemini-lite"),
            ({"FREELLMAPI_KEY": "f", "OMNIROUTE_API_KEY": "o"}, "freellmapi,omniroute"),
            ({"GEMINI_API_KEY": "k", "FREELLMAPI_KEY": "f"}, "gemini,freellmapi,gemini-lite"),
            ({"GEMINI_API_KEY": "k"}, "gemini,gemini-lite"),
            ({"FREELLMAPI_KEY": "f"}, "freellmapi"),
            ({}, "ollama"),
            ({"AIREVIEW_BACKEND": "groq", "GEMINI_API_KEY": "k"}, "groq"),
        ]
        keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "FREELLMAPI_KEY", "OMNIROUTE_API_KEY", "AIREVIEW_BACKEND")
        for env, expected in cases:
            clean = {k: v for k, v in os.environ.items() if k not in keys}
            with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
                self.assertEqual(default_backend(), expected, env)


if __name__ == "__main__":
    unittest.main()
