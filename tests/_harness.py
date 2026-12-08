"""Shared harness: copy the real bridge.py into a fresh temp dir and import it.

Each test gets an isolated bridge root (state/, inbox/, outbox/ all under
the temp dir), so nothing touches the real bridge or its session.
Run from this directory:  python3 test_batch1.py  (etc.)
"""
import importlib.util
import os
import shutil
import sys
import tempfile

BRIDGE_SRC = next(
    (p for p in (
        os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "..", "bridge.py")),
        os.path.expanduser("~/workspace/wechat-bridge/bridge.py"),
    ) if os.path.exists(p)),
    os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "..", "bridge.py")))


def fresh_bridge():
    d = tempfile.mkdtemp(prefix="btest-")
    for sub in ("state", "inbox", "outbox/pending", "outbox/sent", "outbox/dead"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    shutil.copy(BRIDGE_SRC, os.path.join(d, "bridge.py"))
    spec = importlib.util.spec_from_file_location(
        "bridge_under_test", os.path.join(d, "bridge.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, d


def fake_session():
    return {
        "bot_token": "fake-token",
        "baseurl": "https://ilinkai.weixin.qq.com",
        "ilink_bot_id": "bot1@im.bot",
        "ilink_user_id": "user1@im.wechat",
        "saved_at": 1700000000,
    }


def write_last_context(mod, token="ctx1"):
    mod.atomic_write_json(mod.LAST_CONTEXT_FILE,
                          {"from_user_id": "user1@im.wechat",
                           "context_token": token,
                           "message_id": 1, "at": 1700000000})


class Tally:
    def __init__(self):
        self.passed = []
        self.failed = []

    def check(self, name, cond, extra=""):
        (self.passed if cond else self.failed).append(name)
        print(("PASS " if cond else "FAIL ") + name
              + (f" ({extra})" if extra and not cond else ""))

    def summary(self):
        print(f"\n{len(self.passed)} passed, {len(self.failed)} failed: {self.failed}")
        return 1 if self.failed else 0
