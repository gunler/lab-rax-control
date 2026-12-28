"""Run the real v4 proxy against a fake Ollama and check what it counts.

Covers both ways of asking for a streamed answer - Ollama's own API and the
OpenAI-compatible one under /v1 - and that requests which make no tokens leave
the counter of a running answer alone.

    python test_proxy_stats.py
"""

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Importing the state test installs the luma stubs as a side effect.
import test_led_states                              # noqa: F401
import oled_proxy_v4 as P

TOKENS = 20
GAP_S = 0.05
FAILURES = []


def check(label, ok, detail=""):
    print("  %-4s %s%s" % ("ok" if ok else "FAIL", label,
                           "" if ok else "   <- %s" % (detail,)))
    if not ok:
        FAILURES.append(label)


class FakeOllama(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _whole(self, obj):
        body = json.dumps(obj).encode() + b"\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def do_GET(self):
        self._whole({"object": "list", "data": []})

    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/embeddings":
            self._whole({"object": "list", "data": []})
            return
        sse = self.path.startswith("/v1/")
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def event(obj):
            text = json.dumps(obj).encode()
            self._chunk(b"data: " + text + b"\n\n" if sse else text + b"\n")

        time.sleep(0.3)                             # loading the model
        if sse:
            event({"choices": [{"delta": {"role": "assistant", "content": ""}}]})
        for i in range(TOKENS):
            if sse:
                key = "reasoning" if i < 5 else "content"
                event({"choices": [{"delta": {key: "x"}}]})
            else:
                event({"message": {"content": "x"}, "done": False})
            time.sleep(GAP_S)
        if sse:
            event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            if (asked.get("stream_options") or {}).get("include_usage"):
                event({"choices": [], "usage": {"prompt_tokens": 7,
                                                "completion_tokens": 21}})
            self._chunk(b"data: [DONE]\n\n")
        else:
            event({"done": True, "eval_count": 21, "prompt_eval_count": 7})
        self._chunk(b"")


def call(conn, method, path, body=None):
    conn.request(method, path, None if body is None else json.dumps(body))
    return conn.getresponse().read()


def main():
    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
    fake.daemon_threads = True
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    P.UPSTREAM = fake.server_address
    P.LISTEN = ("127.0.0.1", 21435)
    threading.Thread(target=P.start_proxy, daemon=True).start()
    time.sleep(0.3)

    def connect():
        return http.client.HTTPConnection(*P.LISTEN, timeout=10)

    call(connect(), "GET", "/v1/models")
    check("listing models is not a generation", P.request_status() == ("idle", 0, 0.0),
          P.request_status())
    check("listing models does not wake the face", P.LAST_ACTIVITY_AT == 0.0)

    usage = {"stream_options": {"include_usage": True}}
    cases = (("ollama", "/api/chat", {}, 21, 7),
             ("openai", "/v1/chat/completions", {}, TOKENS, 0),
             ("openai with usage", "/v1/chat/completions", usage, 21, 7))
    kept = connect()                                # one connection, reused
    for name, path, body, tokens, prompt in cases:
        got = []
        t = threading.Thread(target=lambda: got.append(call(kept, "POST", path, body)))
        t.start()
        time.sleep(0.15)
        check(name + ": loading before the first token",
              P.request_status()[0] == "loading", P.request_status())
        time.sleep(0.65)
        # What MAX Lite does during an answer: a health check and a search.
        call(connect(), "GET", "/v1/models")
        call(connect(), "POST", "/v1/embeddings", {})
        status, count, tps = P.request_status()
        check(name + ": counts while other requests come and go",
              status == "generating" and count > 3 and tps > 1, (status, count, tps))
        t.join()
        time.sleep(0.1)
        r = P.STATE["current"]
        check(name + ": idle with the right totals",
              r.done and (r.output_tokens, r.prompt_tokens) == (tokens, prompt),
              (r.done, r.output_tokens, r.prompt_tokens))
        check(name + ": the answer got through", bool(got and got[0]))

    if FAILURES:
        raise SystemExit("%d failed" % len(FAILURES))
    print("all ok")


if __name__ == "__main__":
    main()
