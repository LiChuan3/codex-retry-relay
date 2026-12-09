"""Offline test: start a fake upstream and a relay on spare ports, then run client_test.py.

    python tests/run_tests.py

No network access and no real credentials are used. The relay log goes to tests/test_relay.log.
"""
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
UP_PORT, RELAY_PORT = 18798, 18799


def wait_port(port, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return True
        except OSError:
            time.sleep(0.2)
    return False


def main():
    log = os.path.join(HERE, "test_relay.log")
    if os.path.exists(log):
        os.remove(log)
    env = dict(os.environ,
               CODEX_RELAY_UPSTREAM="http://127.0.0.1:%d" % UP_PORT,
               CODEX_RELAY_PORT=str(RELAY_PORT),
               CODEX_RELAY_BUDGET="6",
               CODEX_RELAY_DELAY="1",
               CODEX_RELAY_SETTINGS=os.path.join(HERE, "nonexistent.json"),
               CODEX_RELAY_LOG=log,
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    up = subprocess.Popen([sys.executable, os.path.join(HERE, "fake_upstream.py"), str(UP_PORT)])
    relay = subprocess.Popen([sys.executable, os.path.join(ROOT, "relay.py")], env=env)
    try:
        if not (wait_port(UP_PORT) and wait_port(RELAY_PORT)):
            print("servers did not start")
            return 1
        rc = subprocess.call([sys.executable, os.path.join(HERE, "client_test.py")], timeout=90)
    finally:
        relay.terminate()
        up.terminate()
    print("--- relay log")
    if os.path.exists(log):
        print(open(log, encoding="utf-8").read())
    return rc


if __name__ == "__main__":
    sys.exit(main())
