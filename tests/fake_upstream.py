import http.server, socketserver, json, time, sys
state = {"n": 0}
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        b = json.dumps({"models": ["x"], "auth_seen": bool(self.headers.get("Authorization"))}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n)
        state["n"] += 1; k = state["n"]
        mode = self.path.split("mode=")[-1] if "mode=" in self.path else "normal"
        if mode == "always" or (mode == "normal" and k == 1):
            b = json.dumps({"error": {"code": "server_is_overloaded", "message": "Selected model is at capacity. Please try a different model."}}).encode()
            self.send_response(503); self.send_header("Content-Type", "application/json"); self.send_header("Retry-After", "330"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        self.send_response(200)
        if mode != "noctype": self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
        def ev(o):
            d = ("event: %s\ndata: %s\n\n" % (o["type"], json.dumps(o))).encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(d), d)); self.wfile.flush()
        ev({"type": "response.created", "response": {"id": "r%d" % k}})
        if (mode == "normal" and k == 2) or (mode == "noctype" and k % 2 == 1):
            ev({"type": "response.failed", "response": {"error": {"code": "server_is_overloaded", "message": "Selected model is at capacity."}}})
        else:
            for w in ["he", "llo", " body=%d" % len(body)]:
                time.sleep(0.5); ev({"type": "response.output_text.delta", "delta": w})
            ev({"type": "response.completed", "response": {"id": "r%d" % k, "usage": {"input_tokens": 250000, "input_tokens_details": {"cached_tokens": 240000}, "output_tokens": 300, "output_tokens_details": {"reasoning_tokens": 200}}}})
        self.wfile.write(b"0\r\n\r\n")
class S(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True
S(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
