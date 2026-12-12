"""codex-retry-relay: re-send Codex "model at capacity" rejections in seconds.

Codex with a ChatGPT login (CLI, desktop app and VS Code extension alike) is pointed here
with the top-level config.toml key

    openai_base_url = "http://127.0.0.1:18765/backend-api/codex"

or with `-c openai_base_url=...` on the command line. Requests go to https://chatgpt.com
(through the system proxy unless relay.json sets one), unchanged except for pictures, see
below. Before any model output has been passed on, the relay sorts the upstream answer into:

* capacity rejection (server_is_overloaded, queue_full, ...): re-send after retry_delay_s,
  for up to retry_budget_s per request (default: no limit);
* transient failure (network error, 5xx/52x without a recognised error): re-send for up to
  transient_budget_s, then pass the error on;
* anything else (usage limit, invalid request, ...): pass it on at once.

Only the error object of an error event is inspected, never the echoed conversation, so a
chat that merely mentions "at capacity" is not mistaken for a rejection. Once output has
started nothing is retried. WebSocket upgrades get 426, so Codex falls back to HTTPS, where
each request is self-contained and safe to re-send. If Codex goes away (Esc, exit) the
relay stops retrying.

`relay.py --supervise` keeps the relay alive: it restarts it after a crash or a hang, and
after POST /__relay/restart (sent by install.ps1 after an upgrade; the relay first waits
until no request is in flight). Status: GET /__relay/status (JSON) or /__relay/ (page); both
cover conversation requests (/responses) only, not Codex's periodic model-list refresh.

Pictures: on affected accounts the rejection rate climbs with the number of pictures in the
conversation, up to almost every attempt with four or more, and Codex re-sends every old
picture on every step. So a picture is sent until the model has answered once after it,
and is a one-line text note from then on (trim_old_images). If a step brings several new
pictures and keeps being rejected, they are combined into one numbered sheet
(merge_images_after rejections). Codex's own conversation files are never touched.

Nothing here logs request bodies, headers or tokens.
"""
import base64
import collections
import html
import http.server
import io
import itertools
import json
import os
import re
import select
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request

import requests

NAME = "codex-retry-relay"
VERSION = "2.1.1"

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("CODEX_RELAY_HOME", HERE)
UPSTREAM = os.environ.get("CODEX_RELAY_UPSTREAM", "https://chatgpt.com").rstrip("/")
HOST = "127.0.0.1"
PORT = int(os.environ.get("CODEX_RELAY_PORT", "18765"))
SETTINGS_PATH = os.environ.get("CODEX_RELAY_SETTINGS", os.path.join(HOME, "relay.json"))
LOG_PATH = os.environ.get("CODEX_RELAY_LOG", os.path.join(HOME, "relay.log"))
LOCK_PATH = os.path.join(HOME, "supervisor.lock")
PID_PATH = os.path.join(HOME, "supervisor.pid")

DEFAULTS = {
    "retry_delay_s": float(os.environ.get("CODEX_RELAY_DELAY", "0.5")),
    "retry_budget_s": float(os.environ.get("CODEX_RELAY_BUDGET", "999999999")),
    "transient_budget_s": float(os.environ.get("CODEX_RELAY_TRANSIENT_BUDGET", "120")),
    "proxy": os.environ.get("CODEX_RELAY_PROXY", ""),
    "trim_old_images": True,
    "merge_images_after": 3,  # rejections; 0 = never
    "log_max_mb": 5.0,
    "max_preamble_mb": 16.0,
}

EXIT_STOP, EXIT_RESTART, EXIT_PORT_BUSY = 10, 11, 12
SUPERVISED = os.environ.get("CODEX_RELAY_SUPERVISED") == "1"

# Matched against an error object's code/type/message only (lower-cased).
OVERLOAD_WORDS = (
    "server_is_overloaded", "server_overloaded", "policy_capacity_unavailable", "flex_unavailable",
    "queue_full", "at capacity", "currently overloaded",
)
TRANSIENT_WORDS = (
    "service_unavailable", "server_error", "internal_error", "internal server error", "bad gateway",
    "gateway timeout", "temporarily unavailable",
)
TRANSIENT_STATUS = {500, 502, 503, 504, 520, 521, 522, 523, 524, 529}

# Buffer SSE events until the model actually starts producing output (or the response ends);
# capacity failures can arrive after several metadata events.
CONTENT_PREFIXES = (
    "response.output", "response.reasoning", "response.content_part", "response.function_call",
    "response.custom_tool_call", "response.refusal", "response.web_search", "response.image_generation",
)
TERMINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed", "error", "response.done"}

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailer", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "accept-encoding", "proxy-connection",
}
DROP_RESPONSE = HOP_BY_HOP | {"content-encoding", "set-cookie", "alt-svc"}


def secs(v):
    return "unlimited" if v >= 1e6 else f"{v:g}s"


def is_decisive(etype):
    return bool(etype) and (etype in TERMINAL_EVENTS or etype.startswith(CONTENT_PREFIXES))


# ---------------------------------------------------------------- settings and logging

_settings_cache = {"mtime": None, "data": {}}
_settings_lock = threading.Lock()


def setting(name):
    """relay.json is re-read whenever it changes, so settings apply without a restart."""
    default = DEFAULTS[name]
    with _settings_lock:
        try:
            m = os.path.getmtime(SETTINGS_PATH)
            if m != _settings_cache["mtime"]:
                with open(SETTINGS_PATH, encoding="utf-8") as f:
                    data = json.load(f)
                _settings_cache["data"] = data if isinstance(data, dict) else {}
                _settings_cache["mtime"] = m
        except (OSError, ValueError):
            _settings_cache["data"], _settings_cache["mtime"] = {}, None
        value = _settings_cache["data"].get(name, default)
    if value is None:
        return default
    try:
        return type(default)(value)
    except (TypeError, ValueError):
        return default


_log_lock = threading.Lock()
_log_count = [0]


def log(msg):
    line = time.strftime("%m-%d %H:%M:%S ") + msg + "\n"
    with _log_lock:
        try:
            _log_count[0] += 1
            if _log_count[0] % 200 == 1 and os.path.getsize(LOG_PATH) > setting("log_max_mb") * 1048576:
                os.replace(LOG_PATH, LOG_PATH + ".1")
        except OSError:
            pass
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass


# ---------------------------------------------------------------- state and statistics

_local = threading.local()


def session():
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()  # keeps Cloudflare cookies per worker thread
        _local.s = s
    return s


def proxies():
    p = setting("proxy").strip()
    return {"http": p, "https": p} if p else None


ACTIVE = {"n": 0}
DRAIN = {"code": None}
STARTED = time.time()
_stats_lock = threading.Lock()
STATS = collections.OrderedDict(
    requests=0, ok=0, ok_after_retry=0, capacity_rejections=0, transient_retries=0,
    gave_up=0, errors_passed=0, client_cancelled=0, late_capacity=0,
    old_images_trimmed=0, image_sheets_sent=0,
)
CLIENTS = collections.Counter()
RECENT = collections.deque(maxlen=60)


def active(delta):
    with _stats_lock:
        ACTIVE["n"] += delta


def stat(key, n=1):
    with _stats_lock:
        STATS[key] += n


# ---------------------------------------------------------------- pictures in the conversation

OLD_IMAGE_NOTE = ("[Picture not repeated here: you already saw it in an earlier step. "
                  "If you need to look at it again, open the file again.]")
SHEET_NOTE = ("[New picture {k} of {n}: it is picture {k} on the numbered sheet further down. "
              "If the sheet is too small to read, open this file again on its own.]")
SHEET_INTRO = "[Sheet combining the {n} new pictures, numbered 1 to {n}:]"


def unpack(raw, encoding):
    if not encoding:
        return raw
    if encoding != "zstd":
        raise ValueError("unsupported encoding")
    try:
        import zstandard
    except ImportError:
        from compression import zstd  # Python 3.14+
        return zstd.decompress(raw)
    return zstandard.ZstdDecompressor().decompressobj().decompress(raw)


def pack(req, encoding):
    text = json.dumps(req, ensure_ascii=False, separators=(",", ":"))
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate, e.g. half an emoji in truncated tool output
        raw = json.dumps(req, separators=(",", ":")).encode("ascii")
    if not encoding:
        return raw
    try:
        import zstandard
    except ImportError:
        from compression import zstd
        return zstd.compress(raw)
    return zstandard.ZstdCompressor(level=3).compress(raw)


def model_made(item):
    """True for items the model produced (Codex writes tool outputs only after the whole answer)."""
    kind = str(item.get("type") or "message")
    return kind == "reasoning" or kind.endswith("_call") or (kind == "message" and item.get("role") == "assistant")


def find_images(req):
    """[(parts list, index)] of the pictures the model has already answered after, and of the new ones."""
    items = [i for i in req.get("input") or [] if isinstance(i, dict)]
    last = max((n for n, i in enumerate(items) if model_made(i)), default=-1)
    old, new = [], []
    for n, item in enumerate(items):
        for key in ("content", "output"):
            parts = item.get(key)
            if isinstance(parts, list):
                (old if n < last else new).extend(
                    (parts, i) for i, p in enumerate(parts) if isinstance(p, dict) and p.get("type") == "input_image")
    return old, new


def image_sheet(urls):
    """Combine data: URL pictures into one numbered sheet; returns a data: URL."""
    from PIL import Image, ImageDraw, ImageFont
    pics = []
    for u in urls:
        head, data = u.split(",", 1)
        if not head.startswith("data:image") or "base64" not in head:
            raise ValueError("not an inline picture")
        pics.append(Image.open(io.BytesIO(base64.b64decode(data))).convert("RGBA"))
    cols = 1
    while cols * cols < len(pics):
        cols += 1
    rows = [pics[i:i + cols] for i in range(0, len(pics), cols)]
    gap, label = 16, 40
    width = max(sum(p.width + gap for p in r) for r in rows) + gap
    height = sum(max(p.height for p in r) + label + gap for r in rows) + gap
    sheet = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("arial.ttf", 30)
    except OSError:
        font = ImageFont.load_default()
    y, k = gap, 0
    for r in rows:
        x = gap
        for p in r:
            k += 1
            draw.text((x, y), f"Picture {k}", fill="red", font=font)
            sheet.paste(p, (x, y + label), p)
            x += p.width + gap
        y += max(p.height for p in r) + label + gap
    if max(sheet.size) > 4096:
        sheet.thumbnail((4096, 4096))
    out = io.BytesIO()
    sheet.save(out, "PNG")
    mime = "png"
    if out.tell() > 4 * 1048576:
        out = io.BytesIO()
        sheet.save(out, "JPEG", quality=90)
        mime = "jpeg"
    return f"data:image/{mime};base64," + base64.b64encode(out.getvalue()).decode("ascii")


class Pictures:
    """The pictures of one /responses request. Any surprise leaves the request as Codex sent it."""

    def __init__(self, body, encoding):
        self.body, self.encoding, self.trimmed, self.new, self.req = body, encoding, 0, 0, None
        try:
            raw = unpack(body, encoding)
            if b'"input_image"' not in raw:
                return
            req = json.loads(raw)
            old, new = find_images(req)
            self.new = len(new)
            if old and setting("trim_old_images"):
                for parts, i in old:
                    parts[i] = {"type": "input_text", "text": OLD_IMAGE_NOTE}
                self.body, self.trimmed = pack(req, encoding), len(old)
            if len(new) > 1:
                self.req = req  # kept only while a sheet may still be needed
        except Exception as e:
            log(f"pictures left as they are: {type(e).__name__}")
            self.body, self.trimmed, self.req = body, 0, None

    def merged(self):
        """The request with its new pictures on one sheet, or None if that is not possible."""
        req, self.req = self.req, None
        if req is None:
            return None
        try:
            _, new = find_images(req)
            parts_of = [parts[i] for parts, i in new]
            sheet = {"type": "input_image", "image_url": image_sheet([p["image_url"] for p in parts_of])}
            details = [p["detail"] for p in parts_of if p.get("detail")]
            if details:
                sheet["detail"] = "original" if "original" in details else details[0]
            for k, (parts, i) in enumerate(new, 1):
                parts[i] = {"type": "input_text", "text": SHEET_NOTE.format(k=k, n=len(new))}
            new[-1][0].extend([{"type": "input_text", "text": SHEET_INTRO.format(n=len(new))}, sheet])
            return pack(req, self.encoding)
        except Exception as e:
            log(f"pictures not combined: {type(e).__name__}")
            return None


def client_tag(headers):
    """Which Codex sent the request (the `originator` header, e.g. codex_cli_rs)."""
    raw = headers.get("originator") or headers.get("User-Agent", "").split("/")[0] or "?"
    return re.sub(r"[^A-Za-z0-9_. -]", "", raw)[:32] or "?"


# ---------------------------------------------------------------- classifying answers

class UpstreamResult:
    def __init__(self, resp, prebuf, chunks, kind, sse, seen=None, model=None):
        self.resp, self.prebuf, self.chunks, self.kind, self.sse = resp, prebuf, chunks, kind, sse
        self.seen = seen or []
        self.model = model


def event_error(o):
    err = o.get("error")
    if not isinstance(err, dict):
        r = o.get("response")
        err = r.get("error") if isinstance(r, dict) else None
    return err if isinstance(err, dict) else None


def error_kind(err):
    """overload / transient / final for an error object; None if there is none."""
    if not isinstance(err, dict):
        return None
    text = " ".join(str(err.get(k) or "") for k in ("code", "type", "message")).lower()
    if any(w in text for w in OVERLOAD_WORDS):
        return "overload"
    if any(w in text for w in TRANSIENT_WORDS):
        return "transient"
    return "final"


def describe(data: bytes) -> str:
    """Event type plus error code/message only (never content or headers)."""
    try:
        o = json.loads(data)
        err = event_error(o) if isinstance(o, dict) else None
        if err is None and isinstance(o, dict) and isinstance(o.get("error"), str):
            err = {"message": o["error"]}
        if err is None and isinstance(o, dict) and "detail" in o:
            err = {"message": o["detail"]}
        t = o.get("type") if isinstance(o, dict) else None
        if err is not None:
            return f"{t}[{err.get('code') or err.get('type')}: {str(err.get('message'))[:80]}]"
        return str(t)
    except Exception:
        head = data[:14].decode("ascii", "replace") if data[:14].isascii() else data[:6].hex()
        return f"<{len(data)}B non-json {head!r}>"


def body_kind(status, body: bytes):
    """Kind of a complete (non-SSE) error answer."""
    err = None
    try:
        o = json.loads(body)
        if isinstance(o, dict):
            err = o.get("error")
            if isinstance(err, str):
                err = {"message": err}
            if err is None and "detail" in o:
                err = {"message": str(o["detail"])}
    except Exception:
        pass
    if isinstance(err, dict):
        k = error_kind(err)
        if k in ("overload", "transient"):
            return k
    elif any(w.encode() in body[:4096].lower() for w in OVERLOAD_WORDS):
        return "overload"
    return "transient" if status in TRANSIENT_STATUS else "final"


def classify(resp):
    """Read just enough of the upstream answer to tell a rejection from a real answer."""
    ctype = resp.headers.get("content-type", "")
    chunks = resp.iter_content(chunk_size=None)
    first = b""
    if resp.status_code == 200 and "text/event-stream" not in ctype and "json" not in ctype:
        # chatgpt.com sometimes streams SSE with no content-type; sniff the first bytes
        first = next(chunks, b"")
    if resp.status_code == 200 and (
        "text/event-stream" in ctype or first.lstrip().startswith((b"event:", b"data:", b":"))
    ):
        limit = setting("max_preamble_mb") * 1048576
        buf = b""
        pending = b""
        seen = []
        model = None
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
                o = None
                if data:
                    try:
                        o = json.loads(data)
                    except Exception:
                        o = None
                err = None
                if isinstance(o, dict):
                    etype = o.get("type", etype)
                    err = event_error(o)
                    if etype == "response.created" and model is None:
                        model = (o.get("response") or {}).get("model")
                seen.append(describe(data) if data else str(etype))
                if err is not None or etype in ("response.failed", "error"):
                    k = error_kind(err)
                    if k in ("overload", "transient"):
                        return UpstreamResult(resp, buf, None, k, True, seen, model)
                elif o is None and data and len(data) < 4096 and any(
                    w.encode() in data.lower() for w in OVERLOAD_WORDS
                ):
                    return UpstreamResult(resp, buf, None, "overload", True, seen, model)
                if is_decisive(etype):
                    return UpstreamResult(resp, buf, chunks, "ok", True, seen, model)
            if len(buf) > limit:
                seen.append(f"<preamble over {limit / 1048576:.0f} MB, passing on>")
                return UpstreamResult(resp, buf, chunks, "ok", True, seen, model)
        return UpstreamResult(resp, buf, None, "ok", True, seen, model)  # stream ended during preamble
    body = first + b"".join(chunks)
    kind = "ok" if resp.status_code < 400 else body_kind(resp.status_code, body)
    return UpstreamResult(resp, body, None, kind, False, [f"{ctype or 'no-ctype'} {describe(body)}"])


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


# ---------------------------------------------------------------- HTTP handler

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = NAME

    def log_message(self, *args):
        pass

    def tag(self):
        return f"{self.command} {self.path.split('?')[0]} [{getattr(self, 'client', '?')}]"

    def client_gone(self):
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            if r:
                return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True
        return False

    def wait_or_gone(self, delay):
        """Sleep `delay` seconds; False as soon as Codex has disconnected."""
        end = time.time() + delay
        while True:
            if self.client_gone():
                return False
            left = end - time.time()
            if left <= 0:
                return True
            time.sleep(min(0.25, left))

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

    def send_bytes(self, status, body, ctype="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        path = self.path.split("?")[0]
        if path.startswith("/__relay"):
            self.control()
            return
        if path == "/favicon.ico":  # a browser viewing the status page; never forward it
            self.send_bytes(204, b"")
            return
        active(+1)
        try:
            self.proxy_request()
        finally:
            active(-1)

    # ---- status page and control

    def control(self):
        path = self.path.split("?")[0].rstrip("/")
        if self.command == "GET" and path == "/__relay/status":
            self.send_bytes(200, json.dumps(status(), indent=1).encode())
        elif self.command == "GET" and path == "/__relay":
            self.send_bytes(200, dashboard().encode("utf-8"), "text/html; charset=utf-8")
        elif self.command == "POST" and path in ("/__relay/restart", "/__relay/stop"):
            self.read_body()
            if self.headers.get("X-Relay-Control") != "1":
                self.send_bytes(403, b'{"error": "missing X-Relay-Control: 1"}')
                return
            code = EXIT_RESTART if path.endswith("restart") else EXIT_STOP
            self.send_bytes(202, json.dumps({"draining": True, "active": ACTIVE["n"]}).encode())
            begin_drain(self.server, code)
        else:
            self.send_bytes(404, b'{"error": "unknown relay endpoint"}')

    # ---- proxying

    def relay_error(self, status, code, message):
        body = json.dumps({"error": {"type": "relay_error", "code": code, "message": f"{NAME}: {message}"}}).encode()
        try:
            self.send_bytes(status, body)
        except OSError:
            pass

    def count(self, key, n=1):
        """Statistics cover conversation requests only; everything else is just forwarded."""
        if self.conversation:
            stat(key, n)

    def proxy_request(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_response(426)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        body = self.read_body()
        self.client = client_tag(self.headers)
        self.conversation = self.command == "POST" and "/responses" in self.path.split("?")[0]
        pics = None
        if self.conversation:
            pics = Pictures(body, self.headers.get("Content-Encoding", "").strip().lower())
            body = pics.body
            if pics.trimmed:
                self.count("old_images_trimmed", pics.trimmed)
        self.req_info = f"req {len(body) // 1024}KB {self.headers.get('Content-Encoding', 'plain')}"
        if pics and (pics.trimmed or pics.new):
            self.req_info += f", pictures: {pics.new} new, {pics.trimmed} old left out"
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
        headers["Accept-Encoding"] = "gzip, deflate"
        url = UPSTREAM + self.path
        retry_overload = self.command == "POST"
        retry_transient = self.command in ("POST", "GET")
        self.count("requests")
        if self.conversation:
            with _stats_lock:
                CLIENTS[self.client] += 1
        start = time.time()
        attempt = 0
        rejections = 0
        transient_since = None
        unmerged = None  # the request before its new pictures were combined
        while True:
            attempt += 1
            result, err_name = None, None
            t_send = time.time()
            try:
                resp = session().request(
                    self.command, url, headers=headers, data=body or None, proxies=proxies(),
                    stream=True, timeout=(20, 600), allow_redirects=False,
                )
                self.hdr_s = time.time() - t_send
                result = classify(resp)
                self.first_s = time.time() - t_send
                kind = result.kind
            except requests.RequestException as e:
                kind, err_name = "network", type(e).__name__
            if result is not None and kind != "ok" and kind != "final":
                result.resp.close()
            if unmerged is not None and kind == "final":  # the sheet itself may be what was refused
                log(f"{self.tag()} attempt {attempt}: sheet refused {result.seen[:2]}, back to separate pictures")
                result.resp.close()
                body, unmerged = unmerged, None
                continue

            if kind == "overload" and retry_overload:
                rejections += 1
                self.count("capacity_rejections")
                transient_since = None
                elapsed = time.time() - start
                budget = setting("retry_budget_s")
                if elapsed < budget:
                    delay = min(setting("retry_delay_s"), max(budget - elapsed, 0.1))
                    shape = f" {result.seen[:4]}" if rejections == 1 else ""
                    log(f"{self.tag()} attempt {attempt}: capacity, retry in {round(delay, 2):g}s{shape}")
                    if not self.wait_or_gone(delay):
                        self.cancelled(attempt, start)
                        return
                    if pics and pics.req and 0 < setting("merge_images_after") <= rejections:
                        sheet = pics.merged()
                        if sheet:
                            unmerged, body = body, sheet
                            self.count("image_sheets_sent")
                            self.req_info += ", sent as one sheet"
                            log(f"{self.tag()}: {pics.new} new pictures combined into one sheet")
                    continue
                log(f"{self.tag()} attempt {attempt}: capacity, budget used ({elapsed:.0f}s), passing to Codex")
                self.count("gave_up")
            elif kind in ("transient", "network"):
                now = time.time()
                transient_since = transient_since or now
                what = f"network error {err_name}" if kind == "network" else f"{result.resp.status_code} {result.seen[:2]}"
                if retry_transient:
                    if now - transient_since < setting("transient_budget_s"):
                        self.count("transient_retries")
                        delay = max(setting("retry_delay_s"), 1.0)
                        log(f"{self.tag()} attempt {attempt}: {what}, retry in {delay:g}s")
                        if not self.wait_or_gone(delay):
                            self.cancelled(attempt, start)
                            return
                        continue
                    log(f"{self.tag()} attempt {attempt}: {what}, giving up after {now - transient_since:.0f}s")
                    self.count("gave_up")
                if kind == "network":
                    self.record("unreachable", attempt, start, None)
                    self.relay_error(502, "upstream_unreachable", f"could not reach {UPSTREAM} ({err_name}); check the proxy")
                    return
            break
        self.forward(result, attempt, time.time() - start)

    def cancelled(self, attempt, start):
        log(f"{self.tag()} attempt {attempt}: Codex went away, stopping")
        self.count("client_cancelled")
        self.record("cancelled", attempt, start, None)
        self.close_connection = True

    def record(self, outcome, attempt, start, model):
        if not self.conversation:
            return
        with _stats_lock:
            RECENT.appendleft({
                "time": time.strftime("%H:%M:%S"), "client": getattr(self, "client", "?"),
                "path": self.path.split("?")[0], "outcome": outcome, "attempts": attempt,
                "wait_s": round(time.time() - start, 1), "model": model or "",
            })

    def forward(self, result, attempt, elapsed):
        resp = result.resp
        status_code = resp.status_code
        self.send_response(status_code)
        for k, v in resp.headers.items():
            if k.lower() not in DROP_RESPONSE:
                self.send_header(k, v)
        tag = {"overload": "capacity", "transient": f"{status_code} transient"}.get(result.kind, status_code)
        outcome = "ok" if status_code < 400 and result.kind == "ok" else str(tag)
        if outcome == "ok":
            self.count("ok")
            if attempt > 1:
                self.count("ok_after_retry")
        else:
            self.count("errors_passed")
        if result.chunks is None:
            self.send_header("Content-Length", str(len(result.prebuf)))
            self.end_headers()
            try:
                self.wfile.write(result.prebuf)
            except OSError:
                pass
            resp.close()
            if self.command == "POST" or attempt > 1 or outcome != "ok":
                log(f"{self.tag()} -> {tag} after {attempt} attempt(s), {elapsed:.0f}s; events {result.seen[:6]}")
            self.record(outcome, attempt, time.time() - elapsed, result.model)
            return
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        log(f"{self.tag()} -> streaming ({tag}) after {attempt} attempt(s), {elapsed:.0f}s; model {result.model}; "
            f"{getattr(self, 'req_info', '')}, last try headers {getattr(self, 'hdr_s', 0):.1f}s "
            f"first output {getattr(self, 'first_s', 0):.1f}s; events {result.seen[:8]}")
        self.record(outcome, attempt, time.time() - elapsed, result.model)
        t_stream = time.time()
        tail = result.prebuf[-262144:]
        try:
            if result.prebuf:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(result.prebuf), result.prebuf))
            late = False
            for data in result.chunks:
                if data:
                    if not late and b'"error"' in data and any(w.encode() in data for w in OVERLOAD_WORDS[:2]):
                        late = True
                        self.count("late_capacity")
                        log(f"{self.tag()}: capacity error arrived after output started; passed to Codex")
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                    tail = (tail + data)[-262144:]
            self.wfile.write(b"0\r\n\r\n")
            log(f"{self.tag()}: stream done in {time.time() - t_stream:.0f}s; {usage_summary(tail)}")
        except OSError:
            log(f"{self.tag()}: client closed during stream")
            self.close_connection = True
        except requests.RequestException as e:
            log(f"{self.tag()}: upstream broke during stream ({type(e).__name__})")
            self.close_connection = True
        finally:
            resp.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any


# ---------------------------------------------------------------- status, page, draining

def status():
    with _stats_lock:
        stats, clients, recent = dict(STATS), dict(CLIENTS), list(RECENT)[:20]
    return {
        "name": NAME, "version": VERSION, "pid": os.getpid(), "port": PORT, "upstream": UPSTREAM,
        "supervised": SUPERVISED, "supervisor_pid": int(os.environ.get("CODEX_RELAY_SUPERVISOR_PID") or 0) or None,
        "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(STARTED)),
        "uptime_s": int(time.time() - STARTED), "active": ACTIVE["n"], "draining": DRAIN["code"] is not None,
        "retry_delay_s": setting("retry_delay_s"), "retry_budget_s": setting("retry_budget_s"),
        "transient_budget_s": setting("transient_budget_s"),
        "trim_old_images": setting("trim_old_images"), "merge_images_after": setting("merge_images_after"),
        "proxy": "relay.json" if setting("proxy").strip() else "system",
        "stats": stats, "clients": clients, "recent": recent,
    }


def dashboard():
    s = status()
    e = html.escape
    rows = "".join(
        f"<tr><td>{e(r['time'])}</td><td>{e(r['client'])}</td><td>{e(r['path'])}</td><td>{e(str(r['model']))}</td>"
        f"<td class={'ok' if r['outcome'] == 'ok' else 'bad'}>{e(r['outcome'])}</td><td>{r['attempts']}</td><td>{r['wait_s']}</td></tr>"
        for r in s["recent"]
    ) or "<tr><td colspan=7>no conversation requests yet</td></tr>"
    stats = "".join(f"<tr><th>{e(k)}</th><td>{v}</td></tr>" for k, v in s["stats"].items())
    clients = "".join(f"<tr><th>{e(k)}</th><td>{v}</td></tr>" for k, v in s["clients"].items()) or "<tr><td>none yet</td></tr>"
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="3">
<link rel="icon" href="data:,"><title>{NAME}</title><style>
body{{font:14px system-ui,sans-serif;margin:24px;color:#222}} table{{border-collapse:collapse;margin:8px 24px 16px 0}}
td,th{{border-bottom:1px solid #ddd;padding:4px 10px;text-align:left}} .ok{{color:#176b2c}} .bad{{color:#a4161a}}
.wrap{{display:flex;flex-wrap:wrap}} h1{{font-size:18px}} small{{color:#666}}</style></head><body>
<h1>{NAME} {e(s['version'])}</h1>
<small>pid {s['pid']} · supervised {s['supervised']} · up {s['uptime_s'] // 60} min · active {s['active']} ·
retry every {s['retry_delay_s']:g}s · capacity budget {secs(s['retry_budget_s'])} · transient budget {secs(s['transient_budget_s'])} ·
old pictures {'left out' if s['trim_old_images'] else 'kept'} ·
proxy {e(s['proxy'])} · refreshes every 3 s</small>
<div class=wrap><table>{stats}</table><table><tr><th colspan=2>conversation requests by client</th></tr>{clients}</table></div>
<table><tr><th>time</th><th>client</th><th>path</th><th>model</th><th>outcome</th><th>attempts</th><th>seconds</th></tr>{rows}</table>
</body></html>"""


def begin_drain(server, code):
    """Exit once no request is in flight; the supervisor restarts us (or stops, for EXIT_STOP)."""
    if DRAIN["code"] is not None:
        return
    DRAIN["code"] = code

    def run():
        while ACTIVE["n"] > 0:
            time.sleep(0.1)
        server.shutdown()
        time.sleep(0.2)
        while ACTIVE["n"] > 0:
            time.sleep(0.1)
        log(f"relay {os.getpid()} exiting for {'restart' if code == EXIT_RESTART else 'stop'}")
        os._exit(code)

    threading.Thread(target=run, daemon=True).start()


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows: nobody else may bind this port meanwhile
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        t, v = sys.exc_info()[:2]
        if isinstance(v, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return  # Codex closed an idle keep-alive connection
        log(f"handler error: {t.__name__}: {str(v)[:200]}")


# ---------------------------------------------------------------- supervisor

def relay_healthy(timeout=5):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://{HOST}:{PORT}/__relay/status", timeout=timeout) as r:
            return json.loads(r.read()).get("name") == NAME
    except Exception:
        return False


def take_lock():
    os.makedirs(HOME, exist_ok=True)
    f = open(LOCK_PATH, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def supervise():
    lock = take_lock()
    if lock is None:
        return 0  # another supervisor is already running
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    env = dict(os.environ, CODEX_RELAY_SUPERVISED="1", CODEX_RELAY_SUPERVISOR_PID=str(os.getpid()))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log(f"supervisor {VERSION} started, pid {os.getpid()}")
    backoff, busy_logged = 1.0, False
    try:
        while True:
            t0 = time.time()
            child = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__)], env=env, creationflags=flags)
            failures = 0
            while True:
                try:
                    code = child.wait(timeout=15)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if time.time() - t0 < 20 or DRAIN["code"] is not None:
                    continue
                failures = 0 if relay_healthy() else failures + 1
                if failures >= 3:
                    log(f"supervisor: relay {child.pid} stopped answering, restarting it")
                    child.kill()
            if code == EXIT_STOP:
                log("supervisor stopping")
                return 0
            if code == EXIT_RESTART:
                backoff, busy_logged = 1.0, False
                continue
            if code == EXIT_PORT_BUSY:
                if not busy_logged:
                    log(f"supervisor: port {PORT} is in use, waiting for it to become free")
                    busy_logged = True
                time.sleep(0.3)
                continue
            busy_logged = False
            if time.time() - t0 > 60:
                backoff = 1.0
            log(f"supervisor: relay exited with code {code}, restarting in {backoff:.0f}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
    finally:
        try:
            os.remove(PID_PATH)
        except OSError:
            pass


# ---------------------------------------------------------------- main

def main():
    if "--supervise" in sys.argv[1:]:
        sys.exit(supervise())
    try:
        srv = Server((HOST, PORT), Handler)
    except OSError as e:
        if not SUPERVISED:
            log(f"port {PORT} busy ({e}); not starting")
        sys.exit(EXIT_PORT_BUSY)
    log(f"{NAME} {VERSION} started on {HOST}:{PORT} -> {UPSTREAM}, pid {os.getpid()}, supervised {SUPERVISED}; "
        f"retry every {setting('retry_delay_s'):g}s, capacity budget {secs(setting('retry_budget_s'))}, "
        f"transient budget {secs(setting('transient_budget_s'))}, proxy {'relay.json' if setting('proxy').strip() else 'system'}")
    srv.serve_forever()
    while True:  # shutdown() was called by begin_drain, which will exit the process
        time.sleep(1)


if __name__ == "__main__":
    main()
