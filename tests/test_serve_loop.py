#!/usr/bin/env python3
"""Serve-loop tests (recreated 2026-12-07; the /tmp originals were lost).

Stubs bridge.http_json with scripted getupdates answers and stubs
time.sleep to a no-op, so the 60s stale waits cost nothing.
Covers: all -14 -> 5 hits then return 5 + NEEDS_RELOGIN; -14 twice then
recovery -> self-heal, no marker; transport errors then recovery.
"""
import os
import sys
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Tally, fake_session, fresh_bridge

t = Tally()
bridge, root = fresh_bridge()
bridge.atomic_write_json(bridge.SESSION_FILE, fake_session())


def run_serve(script):
    """script: list of answers; each is ('ok', payload) | ('raise', exc).
    After the script is exhausted, raise KeyboardInterrupt to stop the loop.
    Returns (returncode, http_call_count)."""
    calls = {"n": 0}

    def fake_http(method, url, headers, body=None, timeout=40):
        calls["n"] += 1
        if calls["n"] > len(script):
            raise KeyboardInterrupt()
        kind, val = script[calls["n"] - 1]
        if kind == "raise":
            raise val
        return 200, val

    bridge.http_json = fake_http
    with mock.patch.object(time, "sleep", lambda s: None):
        rc = bridge.cmd_serve(object())
    return rc, calls["n"]


def read_state():
    try:
        return bridge.read_json(bridge.SERVE_STATE_FILE)
    except Exception:
        return {}


STALE = (200, {"errcode": -14})
OK_EMPTY = (200, {"errcode": 0, "get_updates_buf": "c1", "msgs": []})

# --- A. 一直 -14：5 次后认定过期，返回 5，写 NEEDS_RELOGIN ---
rc, n = run_serve([("ok", {"errcode": -14})] * 5)
t.check("A：一直 -14 返回 5", rc == 5, f"rc={rc}")
t.check("A：写了 NEEDS_RELOGIN", os.path.exists(bridge.NEEDS_RELOGIN_FILE))
t.check("A：token_stale.json 已清", not os.path.exists(bridge.STALE_FILE))
t.check("A：state 记 stale_hits=5", read_state().get("stale_hits") == 5,
        f"state={read_state()}")
t.check("A：正好试了 5 次", n == 5, f"n={n}")

# --- B. -14 两次后恢复：自愈，不写标记 ---
if os.path.exists(bridge.NEEDS_RELOGIN_FILE):
    os.remove(bridge.NEEDS_RELOGIN_FILE)
rc, n = run_serve([("ok", {"errcode": -14}), ("ok", {"errcode": -14}),
                   ("ok", {"errcode": 0, "get_updates_buf": "c1", "msgs": []})])
t.check("B：恢复后返回 0（KeyboardInterrupt 退出）", rc == 0, f"rc={rc}")
t.check("B：没写 NEEDS_RELOGIN", not os.path.exists(bridge.NEEDS_RELOGIN_FILE))
t.check("B：token_stale.json 已清", not os.path.exists(bridge.STALE_FILE))
t.check("B：state stale_hits 归 0", read_state().get("stale_hits") == 0,
        f"state={read_state()}")
t.check("B：记了最近轮询成功", read_state().get("last_poll_ok_at") is not None)
t.check("B：cursor 已保存", open(bridge.SYNC_BUF_FILE).read().strip() == "c1")

# --- C. 传输异常两次后恢复 ---
rc, n = run_serve([("raise", ConnectionError("down")),
                   ("raise", ConnectionError("down")),
                   ("ok", {"errcode": 0, "get_updates_buf": "c2", "msgs": []})])
t.check("C：异常后恢复返回 0", rc == 0, f"rc={rc}")
t.check("C：恢复后 last_poll_error 已清", read_state().get("last_poll_error") is None)

sys.exit(t.summary())
