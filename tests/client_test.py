import requests, time, json, socket
base = "http://127.0.0.1:18799/backend-api/codex"
s = requests.Session(); s.trust_env = False
t = time.time()
r = s.post(base + "/responses", data=b'{"input":"hi"}', headers={"Authorization": "Bearer test", "Content-Type": "application/json"}, stream=True)
print("status", r.status_code, r.headers.get("content-type"))
last = t
for line in r.iter_lines():
    if line.startswith(b"data:"):
        o = json.loads(line[5:]); print(f"  +{time.time()-t:5.1f}s", o["type"], o.get("delta", ""))
print("total", round(time.time() - t, 1), "s")
r = s.get(base + "/models", headers={"Authorization": "Bearer test"}); print("models", r.status_code, r.text)
# websocket upgrade -> 426
sk = socket.create_connection(("127.0.0.1", 18799)); sk.sendall(b"GET /backend-api/codex/responses HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n"); print("ws:", sk.recv(200).split(b"\r\n")[0])
# budget exhaustion -> passthrough 503
t = time.time(); r = s.post(base + "/responses?mode=always", data=b"{}"); print("always-overload:", r.status_code, r.headers.get("Retry-After"), r.text[:60], round(time.time()-t,1), "s")
# SSE without content-type: first overload (odd k), then success
t = time.time(); r = s.post(base + "/responses?mode=noctype", data=b"{}", stream=True)
print("noctype:", r.status_code, [json.loads(l[5:])["type"] for l in r.iter_lines() if l.startswith(b"data:")], round(time.time()-t,1), "s")
