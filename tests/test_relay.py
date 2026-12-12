"""Offline tests: a fake upstream plus real relay processes on spare ports.
No network access, no real account. Run:  python tests/run_tests.py"""
import base64
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

import requests
import zstandard
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
RELAY = os.path.join(os.path.dirname(HERE), "relay.py")
UP, RP, SP = 18796, 18799, 18797
NOPROXY = {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}


def wait_port(port, timeout=10, up=True):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            if up:
                return True
        except OSError:
            if not up:
                return True
        time.sleep(0.1)
    return False


def relay_env(home, port, **extra):
    env = dict(os.environ, CODEX_RELAY_HOME=home, CODEX_RELAY_PORT=str(port),
               CODEX_RELAY_UPSTREAM="http://127.0.0.1:%d" % UP, CODEX_RELAY_DELAY="0.2",
               CODEX_RELAY_BUDGET="6", CODEX_RELAY_TRANSIENT_BUDGET="3", **NOPROXY)
    env.pop("CODEX_RELAY_SETTINGS", None)
    env.pop("CODEX_RELAY_LOG", None)
    env.update(extra)
    return env


def client():
    s = requests.Session()
    s.trust_env = False
    return s


def events(resp):
    return [json.loads(l[5:])["type"] for l in resp.iter_lines() if l.startswith(b"data:")]


class RelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp(prefix="relaytest-")
        cls.up = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_upstream.py"), str(UP)])
        cls.relay = subprocess.Popen([sys.executable, RELAY], env=relay_env(cls.home, RP))
        assert wait_port(UP) and wait_port(RP), "servers did not start"
        cls.base = "http://127.0.0.1:%d/backend-api/codex" % RP
        cls.s = client()

    @classmethod
    def tearDownClass(cls):
        cls.relay.terminate()
        cls.up.terminate()
        cls.relay.wait()
        cls.up.wait()
        if os.environ.get("SHOW_LOG"):
            print(open(os.path.join(cls.home, "relay.log"), encoding="utf-8").read())
        shutil.rmtree(cls.home, ignore_errors=True)

    def post(self, mode, stream=True):
        return self.s.post(self.base + "/responses?mode=" + mode, data=b'{"input":"hi"}', stream=stream,
                           headers={"Authorization": "Bearer test", "originator": "codex_test"})

    def count(self, mode):
        return client().get("http://127.0.0.1:%d/__count" % UP).json().get(mode, 0)

    def test_capacity_503_then_sse_failure_then_success(self):
        r = self.post("normal")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(events(r)[-1], "response.completed")
        self.assertEqual(self.count("normal"), 3)

    def test_sse_without_content_type(self):
        r = self.post("noctype")
        self.assertEqual(events(r)[-1], "response.completed")
        self.assertEqual(self.count("noctype"), 2)

    def test_queue_full_error_event_is_retried(self):
        r = self.post("queue")
        self.assertEqual(events(r)[-1], "response.completed")
        self.assertEqual(self.count("queue"), 2)

    def test_echoed_words_do_not_trigger_retry(self):
        r = self.post("echo")
        self.assertEqual(events(r)[-1], "response.failed")
        self.assertEqual(self.count("echo"), 1)

    def test_usage_limit_passed_at_once(self):
        t = time.time()
        r = self.post("usage", stream=False)
        self.assertEqual(r.status_code, 429)
        self.assertIn("usage_limit_reached", r.text)
        self.assertEqual(self.count("usage"), 1)
        self.assertLess(time.time() - t, 2)

    def test_bad_gateway_is_retried(self):
        r = self.post("e502")
        self.assertEqual(events(r)[-1], "response.completed")
        self.assertEqual(self.count("e502"), 3)

    def test_bad_gateway_gives_up_after_transient_budget(self):
        t = time.time()
        r = self.post("e502always", stream=False)
        self.assertEqual(r.status_code, 502)
        self.assertTrue(2.5 < time.time() - t < 8, time.time() - t)

    def test_dropped_connection_is_retried(self):
        r = self.post("drop")
        self.assertEqual(events(r)[-1], "response.completed")
        self.assertEqual(self.count("drop"), 2)

    def test_capacity_budget_then_passed_to_codex(self):
        t = time.time()
        r = self.post("always", stream=False)
        self.assertEqual(r.status_code, 503)
        self.assertIn("server_is_overloaded", r.text)
        self.assertTrue(5.5 < time.time() - t < 12, time.time() - t)

    def test_late_error_is_not_retried(self):
        r = self.post("late")
        self.assertEqual(events(r), ["response.created", "response.output_text.delta", "error"])
        self.assertEqual(self.count("late"), 1)

    def test_client_cancel_stops_retrying(self):
        sk = socket.create_connection(("127.0.0.1", RP))
        sk.sendall(b"POST /backend-api/codex/responses?mode=always HTTP/1.1\r\nHost: x\r\n"
                   b"Content-Length: 2\r\n\r\n{}")
        time.sleep(1.5)
        sk.close()
        time.sleep(1.0)
        n = self.count("always")
        time.sleep(1.5)
        self.assertEqual(self.count("always"), n)

    # ---- pictures

    def send(self, mode, req, encoding=None, raw=None):
        data = raw if raw is not None else json.dumps(req).encode()
        headers = {"originator": "codex_test"}
        if encoding == "zstd":
            data = zstandard.ZstdCompressor().compress(data)
            headers["Content-Encoding"] = "zstd"
        r = self.s.post(self.base + "/responses?mode=" + mode, data=data, headers=headers)
        last = client().get("http://127.0.0.1:%d/__last?mode=%s" % (UP, mode)).json()
        got = base64.b64decode(last["body"])
        if last["encoding"] == "zstd":
            got = zstandard.ZstdDecompressor().decompressobj().decompress(got)
        return r, data, got

    @staticmethod
    def pic(color="red", size=(40, 30)):
        b = io.BytesIO()
        Image.new("RGB", size, color).save(b, "PNG")
        return {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()}

    def conversation(self, *new):
        return {"model": "m", "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "看图 \ud83d"}, self.pic("blue")]},
            {"type": "reasoning", "encrypted_content": "x"},
            {"type": "function_call", "call_id": "a", "name": "view_image", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "a", "output": [{"type": "input_text", "text": "old.png"}, self.pic("green")]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "looking"}]},
            {"type": "custom_tool_call", "call_id": "b", "name": "exec", "input": "x"},
            {"type": "custom_tool_call_output", "call_id": "b", "output": [{"type": "input_text", "text": "new.png"}, *new]},
        ]}

    def test_old_pictures_become_notes_new_ones_stay(self):
        for enc in (None, "zstd"):
            req, new = self.conversation(self.pic()), self.pic()
            r, _, got = self.send("picsok", req, enc)
            self.assertEqual(r.status_code, 200)
            out = json.loads(got)
            self.assertEqual(out["input"][0]["content"][0], req["input"][0]["content"][0])
            for part in (out["input"][0]["content"][1], out["input"][3]["output"][1]):
                self.assertEqual(part["type"], "input_text")
                self.assertIn("already saw it", part["text"])
            self.assertEqual(out["input"][6]["output"][1], new)
            for i in (1, 2, 4, 5):
                self.assertEqual(out["input"][i], req["input"][i])

    def test_requests_without_old_pictures_are_untouched(self):
        for req in ({"input": "text with \"input_image\" in it"}, {"input": [{"role": "user", "content": [self.pic()]}]}):
            _, sent, got = self.send("picsok", req)
            self.assertEqual(sent, got)
        _, sent, got = self.send("picsok", None, raw=b'{"input_image" broken json')
        self.assertEqual(sent, got)

    def test_several_new_pictures_are_combined_after_rejections(self):
        req = self.conversation(self.pic("red", (300, 200)), self.pic("lime", (100, 400)), self.pic("blue", (50, 50)))
        r, _, got = self.send("picsmany", req)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.count("picsmany"), 4)  # 3 rejections, then the sheet
        parts = json.loads(got)["input"][6]["output"]
        pics = [p for p in parts if p["type"] == "input_image"]
        self.assertEqual(len(pics), 1)
        self.assertIn("New picture 2 of 3", parts[2]["text"])
        sheet = Image.open(io.BytesIO(base64.b64decode(pics[0]["image_url"].split(",", 1)[1])))
        colors = {c for _, c in sheet.convert("RGB").getcolors(10 ** 6)}
        self.assertTrue({(255, 0, 0), (0, 255, 0), (0, 0, 255)} <= colors)

    def test_refused_sheet_falls_back_to_separate_pictures(self):
        r, _, got = self.send("picsrefuse", self.conversation(self.pic("red"), self.pic("lime")))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(got.count(b"data:image"), 2)

    def test_single_new_picture_is_never_replaced(self):
        new = self.pic()
        r, _, got = self.send("picsone", self.conversation(new))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(json.loads(got)["input"][6]["output"][1], new)

    def test_get_websocket_status_dashboard_control(self):
        r = self.s.get(self.base + "/models", headers={"Authorization": "Bearer test"})
        self.assertEqual(r.json(), {"models": ["x"], "auth_seen": True})
        sk = socket.create_connection(("127.0.0.1", RP))
        sk.sendall(b"GET /backend-api/codex/responses HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n"
                   b"Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.assertIn(b" 426 ", sk.recv(200).split(b"\r\n")[0])
        sk.close()
        st = self.s.get("http://127.0.0.1:%d/__relay/status" % RP).json()
        self.assertEqual(st["name"], "codex-retry-relay")
        self.assertFalse(st["supervised"])
        self.assertEqual(st["retry_delay_s"], 0.2)
        page = self.s.get("http://127.0.0.1:%d/__relay/" % RP)
        self.assertIn("codex-retry-relay", page.text)
        self.assertIn('rel="icon"', page.text)
        before = self.s.get("http://127.0.0.1:%d/__relay/status" % RP).json()["stats"]["requests"]
        self.assertEqual(self.s.get("http://127.0.0.1:%d/favicon.ico" % RP).status_code, 204)
        self.assertEqual(self.s.get("http://127.0.0.1:%d/__relay/status" % RP).json()["stats"]["requests"], before)
        r = self.s.post("http://127.0.0.1:%d/__relay/stop" % RP)
        self.assertEqual(r.status_code, 403)

    def test_statistics_cover_conversation_requests_only(self):
        def st():
            return self.s.get("http://127.0.0.1:%d/__relay/status" % RP).json()
        before = st()
        self.s.get(self.base + "/models", headers={"originator": "only_models"})
        after = st()
        self.assertEqual(after["stats"], before["stats"])
        self.assertNotIn("only_models", after["clients"])
        self.assertFalse([r for r in after["recent"] if not r["path"].endswith("/responses")])
        self.s.post(self.base + "/responses?mode=counted", data=b'{"input":"hi"}', headers={"originator": "counted"})
        after = st()
        self.assertEqual(after["stats"]["requests"], before["stats"]["requests"] + 1)
        self.assertEqual(after["stats"]["ok"], before["stats"]["ok"] + 1)
        self.assertEqual(after["clients"]["counted"], 1)
        self.assertEqual(after["recent"][0]["client"], "counted")

    def test_settings_file_hot_reload(self):
        path = os.path.join(self.home, "relay.json")
        with open(path, "w") as f:
            json.dump({"retry_delay_s": 0.3, "proxy": None}, f)
        try:
            st = self.s.get("http://127.0.0.1:%d/__relay/status" % RP).json()
            self.assertEqual(st["retry_delay_s"], 0.3)
            self.assertEqual(st["proxy"], "system")
        finally:
            os.remove(path)


class SupervisorTest(unittest.TestCase):
    def status(self):
        try:
            return client().get("http://127.0.0.1:%d/__relay/status" % SP, timeout=2).json()
        except Exception:
            return None

    def wait_status(self, cond, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            st = self.status()
            if st and cond(st):
                return st
            time.sleep(0.2)
        self.fail("relay did not reach the expected state")

    def test_supervisor_restarts_and_stops(self):
        home = tempfile.mkdtemp(prefix="relaysup-")
        env = relay_env(home, SP)
        up = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_upstream.py"), str(UP + 10)])
        env["CODEX_RELAY_UPSTREAM"] = "http://127.0.0.1:%d" % (UP + 10)
        sup = subprocess.Popen([sys.executable, RELAY, "--supervise"], env=env)
        try:
            st = self.wait_status(lambda s: s["supervised"])
            self.assertEqual(st["supervisor_pid"], sup.pid)
            # a second supervisor exits at once
            self.assertEqual(subprocess.call([sys.executable, RELAY, "--supervise"], env=env, timeout=10), 0)
            # crash -> restarted
            first = st["pid"]
            subprocess.call(["taskkill", "/F", "/PID", str(first)] if os.name == "nt" else ["kill", "-9", str(first)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            st = self.wait_status(lambda s: s["pid"] != first)
            # graceful restart (e.g. after an upgrade)
            second = st["pid"]
            r = client().post("http://127.0.0.1:%d/__relay/restart" % SP, headers={"X-Relay-Control": "1"})
            self.assertEqual(r.status_code, 202)
            st = self.wait_status(lambda s: s["pid"] != second)
            # stop -> supervisor exits too
            client().post("http://127.0.0.1:%d/__relay/stop" % SP, headers={"X-Relay-Control": "1"})
            self.assertEqual(sup.wait(timeout=15), 0)
            self.assertTrue(wait_port(SP, up=False))
        finally:
            if sup.poll() is None:
                sup.kill()
            up.terminate()
            if os.environ.get("SHOW_LOG"):
                print(open(os.path.join(home, "relay.log"), encoding="utf-8").read())
            shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
