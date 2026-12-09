"""Local relay for Codex: retry "model at capacity" rejections quickly instead of
waiting the 5-6 minutes the server asks for.

Codex (ChatGPT login) is pointed here with
    -c openai_base_url="http://127.0.0.1:18765/backend-api/codex"
Every request is forwarded unchanged to https://chatgpt.com through the system
proxy (HTTPS_PROXY). When the upstream answer is a capacity rejection
(server_is_overloaded / policy_capacity_unavailable), the relay waits retry_delay_s
and sends the same request again, for up to retry_budget_s seconds per Codex request.
After that the rejection is passed through and Codex falls back to its own retry.
Both values are read from relay.json next to this file and reloaded when it changes.
Codex has no timeout while waiting for response headers, so a large budget is safe.

WebSocket upgrades are answered with 426 so Codex switches that session to HTTPS,
where each request is self-contained and can be safely re-sent.

Nothing here logs request bodies, headers or tokens.
"""
import http.server
import itertools
import json
import os
import random
import re
import select
import socket
import socketserver
import sys
import threading
import time

import requests

UPSTREAM = os.environ.get("CODEX_RELAY_UPSTREAM", "https://chatgpt.com").rstrip("/")
HOST = "127.0.0.1"
PORT = int(os.environ.get("CODEX_RELAY_PORT", "18765"))
RETRY_BUDGET = float(os.environ.get("CODEX_RELAY_BUDGET", "240"))
RETRY_DELAY = float(os.environ.get("CODEX_RELAY_DELAY", "1"))
SETTINGS_PATH = os.environ.get(
    "CODEX_RELAY_SETTINGS", os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.json")
)
LOG_PATH = os.environ.get(
    "CODEX_RELAY_LOG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "relay.log")
)

OVERLOAD_MARKERS = (b"server_is_overloaded", b"policy_capacity_unavailable", b"at capacity")
# Buffer SSE events until the model actually starts producing output (or the response ends);
# capacity failures can arrive after several metadata events.
CONTENT_PREFIXES = (
    "response.output", "response.reasoning", "response.content_part", "response.function_call",
    "response.custom_tool_call", "response.refusal", "response.web_search", "response.image_generation",
)
TERMINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed", "error", "response.done"}


def is_decisive(etype):
    return bool(etype) and (etype in TERMINAL_EVENTS or etype.startswith(CONTENT_PREFIXES))
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailer", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "accept-encoding", "proxy-connection",
}
DROP_RESPONSE = HOP_BY_HOP | {"content-encoding", "set-cookie", "alt-svc"}

_log_lock = threading.Lock()
_local = threading.local()


def log(msg):
    line = time.strftime("%m-%d %H:%M:%S ") + msg
    with _log_lock:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def session():
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()  # keeps Cloudflare cookies per worker thread
        _local.s = s
    return s


_settings_cache = {"mtime": None, "data": {}}


def setting(name, default):
    """Read relay.json on demand so retry_delay_s / retry_budget_s can change without a restart."""
    try:
        m = os.path.getmtime(SETTINGS_PATH)
        if m != _settings_cache["mtime"]:
            with open(SETTINGS_PATH, encoding="utf-8") as f:
                _settings_cache["data"] = json.load(f)
            _settings_cache["mtime"] = m
        return float(_settings_cache["data"].get(name, default))
    except (OSError, ValueError, TypeError):
        return default


def retry_delay(attempt):
    return setting("retry_delay_s", RETRY_DELAY)


def retry_budget():
    return setting("retry_budget_s", RETRY_BUDGET)


ACTIVE = {"n": 0}
_active_lock = threading.Lock()


def active(delta):
    with _active_lock:
        ACTIVE["n"] += delta


def is_overload(data: bytes) -> bool:
    return any(m in data for m in OVERLOAD_MARKERS)


class UpstreamResult:
    def __init__(self, resp, prebuf, chunks, overload, sse, seen=None):
        self.resp, self.prebuf, self.chunks, self.overload, self.sse = resp, prebuf, chunks, overload, sse
        self.seen = seen or []


def describe(data: bytes) -> str:
    """Event type plus error code/message only (never content or headers)."""
    try:
        o = json.loads(data)
        err = o.get("error") or (o.get("response") or {}).get("error")
        t = o.get("type")
        if isinstance(err, dict):
            return f"{t}[{err.get('code') or err.get('type')}: {str(err.get('message'))[:80]}]"
        return str(t)
    except Exception:
        head = data[:14].decode("ascii", "replace") if data[:14].isascii() else data[:6].hex()
        return f"<{len(data)}B non-json {head!r}>"


def classify(resp):
    """Read just enough of the upstream answer to tell a capacity rejection from a real one."""
    ctype = resp.headers.get("content-type", "")
    chunks = resp.iter_content(chunk_size=None)
    first = b""
    if resp.status_code == 200 and "text/event-stream" not in ctype and "json" not in ctype:
        # chatgpt.com sometimes streams SSE with no content-type; sniff the first bytes
        first = next(chunks, b"")
    if resp.status_code == 200 and (
        "text/event-stream" in ctype or first.lstrip().startswith((b"event:", b"data:", b":"))
    ):
        buf = b""
        pending = b""
        seen = []
        for chunk in itertools.chain([first] if first else [], chunks):
            buf += chunk
            pending += chunk
            while True:
                pending = pending.replace(b"\r\n", b"\n")
                idx = pending.find(b"\n\n")
                if idx < 0:
                    break
                event, pending = pending[:idx], pending[idx + 2:]
                data = b"\n".join(l[5:].strip() for l in event.split(b"\n") if l.startswith(b"data:"))
                etype = None
                for l in event.split(b"\n"):
                    if l.startswith(b"event:"):
                        etype = l[6:].strip().decode("utf-8", "replace")
                has_error = False
                if data:
                    try:
                        o = json.loads(data)
                        etype = o.get("type", etype)
                        has_error = bool(o.get("error") or (o.get("response") or {}).get("error"))
                    except Exception:
                        has_error = etype is None
                seen.append(describe(data) if data else str(etype))
                if (has_error or etype in ("response.failed", "error")) and is_overload(data):
                    return UpstreamResult(resp, buf, None, True, True, seen)
                if not is_decisive(etype):
                    continue
                return UpstreamResult(resp, buf, chunks, False, True, seen)
        return UpstreamResult(resp, buf, None, False, True, seen)  # stream ended during preamble
    body = first + b"".join(chunks)
    overload = resp.status_code in (429, 500, 502, 503, 529) and is_overload(body)
    return UpstreamResult(resp, body, None, overload, False, [f"{ctype or 'no-ctype'} {describe(body)}"])


def usage_summary(tail: bytes) -> str:
    """Token counts from the final response.completed event (numbers only)."""
    i = tail.rfind(b'"usage"')
    if i < 0:
        return "no usage"
    seg = tail[i:i + 2000]
    def num(key):
        m = re.search(rb'"' + key + rb'"\s*:\s*(\d+)', seg)
        return int(m.group(1)) if m else None
    inp, cached, out, reas = num(b"input_tokens"), num(b"cached_tokens"), num(b"output_tokens"), num(b"reasoning_tokens")
    return f"in {inp} cached {cached} out {out} reasoning {reas}"


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "codex-retry-relay"

    def log_message(self, *args):
        pass

    def client_gone(self):
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            if r:
                return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True
        return False

    def read_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            out = b""
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def handle_any(self):
        if self.path == "/__relay/status":
            b = json.dumps({"active": ACTIVE["n"], "pid": os.getpid(),
                            "retry_delay_s": retry_delay(1), "retry_budget_s": retry_budget()}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        active(+1)
        try:
            self.proxy_request()
        finally:
            active(-1)

    def proxy_request(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_response(426)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        body = self.read_body()
        self.req_info = f"req {len(body) // 1024}KB {self.headers.get('Content-Encoding', 'plain')}"
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["Accept-Encoding"] = "gzip, deflate"
        url = UPSTREAM + self.path
        retryable = self.command == "POST"
        start = time.time()
        attempt = 0
        while True:
            attempt += 1
            try:
                t_send = time.time()
                resp = session().request(
                    self.command, url, headers=headers, data=body or None,
                    stream=True, timeout=(20, 600), allow_redirects=False,
                )
                self.hdr_s = time.time() - t_send
                result = classify(resp)
                self.first_s = time.time() - t_send
            except requests.RequestException as e:
                if retryable and time.time() - start < retry_budget() and not self.client_gone():
                    log(f"{self.command} {self.path} attempt {attempt}: network error {type(e).__name__}, retrying")
                    time.sleep(retry_delay(attempt))
                    continue
                log(f"{self.command} {self.path} attempt {attempt}: network error {type(e).__name__}, giving up")
                self.send_error(502, "relay upstream error")
                return
            if result.overload and retryable:
                resp.close()
                elapsed = time.time() - start
                if self.client_gone():
                    log(f"{self.command} {self.path} attempt {attempt}: capacity; client went away, stopping")
                    self.close_connection = True
                    return
                budget = retry_budget()
                if elapsed < budget:
                    delay = min(retry_delay(attempt), max(budget - elapsed, 0.5))
                    shape = f" {result.seen[:4]}" if attempt == 1 else ""
                    log(f"{self.command} {self.path} attempt {attempt}: capacity, retry in {delay:.0f}s{shape}")
                    time.sleep(delay)
                    continue
                log(f"{self.command} {self.path} attempt {attempt}: capacity, budget used ({elapsed:.0f}s), passing to Codex")
            break
        self.forward(result, attempt, time.time() - start)

    def forward(self, result, attempt, elapsed):
        resp = result.resp
        self.send_response(resp.status_code)
        for k, v in resp.headers.items():
            if k.lower() not in DROP_RESPONSE:
                self.send_header(k, v)
        tag = "capacity" if result.overload else resp.status_code
        if result.chunks is None:
            self.send_header("Content-Length", str(len(result.prebuf)))
            self.end_headers()
            try:
                self.wfile.write(result.prebuf)
            except OSError:
                pass
            resp.close()
            if self.command == "POST" or attempt > 1:
                log(f"{self.command} {self.path} -> {tag} after {attempt} attempt(s), {elapsed:.0f}s; events {result.seen[:6]}")
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        log(f"{self.command} {self.path} -> streaming ({tag}) after {attempt} attempt(s), {elapsed:.0f}s; "
            f"{getattr(self, 'req_info', '')}, last try headers {getattr(self, 'hdr_s', 0):.1f}s first output {getattr(self, 'first_s', 0):.1f}s; events {result.seen[:8]}")
        t_stream = time.time()
        tail = result.prebuf[-262144:]
        try:
            for data in [result.prebuf] if result.prebuf else []:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            late = False
            for data in result.chunks:
                if data:
                    if not late and b"server_is_overloaded" in data:
                        late = True
                        log(f"{self.command} {self.path}: capacity error arrived after output started; passed to Codex")
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                    tail = (tail + data)[-262144:]
            self.wfile.write(b"0\r\n\r\n")
            log(f"{self.command} {self.path}: stream done in {time.time() - t_stream:.0f}s; {usage_summary(tail)}")
        except OSError:
            log(f"{self.command} {self.path}: client closed during stream")
            self.close_connection = True
        except requests.RequestException as e:
            log(f"{self.command} {self.path}: upstream broke during stream ({type(e).__name__})")
            self.close_connection = True
        finally:
            resp.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def main():
    try:
        srv = Server((HOST, PORT), Handler)
    except OSError as e:
        print(f"port {PORT} busy: {e}", file=sys.stderr)
        sys.exit(1)
    log(f"relay started on {HOST}:{PORT} -> {UPSTREAM}, budget {retry_budget():.0f}s, delay {retry_delay(1):g}s, pid {os.getpid()}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
