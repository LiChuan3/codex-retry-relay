"""Fake chatgpt.com for the offline tests. The ?mode= query picks the behaviour; each mode
counts its own requests, so a test can say "fail twice, then succeed"."""
import base64
import collections
import http.server
import json
import socketserver
import sys
import time

COUNT = collections.Counter()
LAST = {}  # mode -> the last body received

OVERLOAD = {"type": "service_unavailable_error", "code": "server_is_overloaded",
            "message": "Our servers are currently overloaded. Please try again later."}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def json(self, status, obj, ctype="application/json"):
        b = json.dumps(obj).encode() if not isinstance(obj, bytes) else obj
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/__count"):
            return self.json(200, dict(COUNT))
        if self.path.startswith("/__last"):
            return self.json(200, LAST.get(self.path.split("mode=")[-1]))
        self.json(200, {"models": ["x"], "auth_seen": bool(self.headers.get("Authorization"))})

    def sse_start(self, ctype=True):
        self.send_response(200)
        if ctype:
            self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def ev(self, o):
        d = ("event: %s\ndata: %s\n\n" % (o["type"], json.dumps(o))).encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(d), d))
        self.wfile.flush()

    def ok_stream(self, k, body):
        for w in ["he", "llo", " body=%d" % len(body)]:
            time.sleep(0.2)
            self.ev({"type": "response.output_text.delta", "delta": w})
        self.ev({"type": "response.completed", "response": {"id": "r%d" % k, "usage": {
            "input_tokens": 250000, "input_tokens_details": {"cached_tokens": 240000},
            "output_tokens": 300, "output_tokens_details": {"reasoning_tokens": 200}}}})
        self.wfile.write(b"0\r\n\r\n")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        mode = self.path.split("mode=")[-1] if "mode=" in self.path else "normal"
        COUNT[mode] += 1
        k = COUNT[mode]
        LAST[mode] = {"body": base64.b64encode(body).decode(), "encoding": self.headers.get("Content-Encoding", "")}
        if mode.startswith("pics"):
            n = body.count(b"data:image") if not LAST[mode]["encoding"] else 0
            if mode == "picsrefuse" and b"numbered sheet" in body:
                return self.json(400, {"error": {"type": "invalid_request_error", "message": "bad picture"}})
            if (mode in ("picsmany", "picsrefuse") and n > 1 and k < 8) or (mode == "picsone" and k < 6):
                return self.json(503, {"error": OVERLOAD})
        created = {"type": "response.created", "response": {"id": "r%d" % k, "model": "gpt-test", "error": None}}
        if mode == "always" or (mode == "normal" and k == 1):
            return self.json(503, {"error": OVERLOAD})
        if mode == "usage":
            return self.json(429, {"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached"}})
        if mode in ("e502", "e502always") and (mode == "e502always" or k <= 2):
            return self.json(502, b"<html><body>502 Bad gateway</body></html>", "text/html")
        if mode == "drop" and k == 1:
            self.close_connection = True
            return
        self.sse_start(ctype=(mode != "noctype"))
        self.ev(created)
        if (mode == "normal" and k == 2) or (mode == "noctype" and k % 2 == 1):
            self.ev({"type": "response.in_progress", "response": {"id": "r%d" % k}})
            self.ev({"type": "response.failed", "response": {"error": OVERLOAD}})
            return self.wfile.write(b"0\r\n\r\n")
        if mode == "queue" and k == 1:
            self.ev({"type": "error", "error": {"type": "service_unavailable_error", "code": "queue_full",
                                                "message": "Too many requests in queue."}})
            return self.wfile.write(b"0\r\n\r\n")
        if mode == "echo":
            # The echoed conversation mentions capacity errors, but the real error is different:
            # it must be passed on at once, not retried.
            self.ev({"type": "response.in_progress", "response": {
                "instructions": "user asked about server_is_overloaded / at capacity / queue_full"}})
            self.ev({"type": "response.failed", "response": {"error": {
                "type": "invalid_request_error", "code": "context_length_exceeded",
                "message": "Your input exceeds the context window of this model."}}})
            return self.wfile.write(b"0\r\n\r\n")
        if mode == "late":
            self.ev({"type": "response.output_text.delta", "delta": "partial"})
            self.ev({"type": "error", "error": OVERLOAD})
            return self.wfile.write(b"0\r\n\r\n")
        self.ok_stream(k, body)


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    S(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
