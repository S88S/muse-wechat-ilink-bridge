#!/usr/bin/env python3
"""Batch-2 tests (2026-12-07).

Covers: backup naming + content, prune keeps the newest N and never touches
non-matching files, same-minute collision gets a seconds suffix, serve
startup refreshes started_at (the stale-status bug), BOT_AGENT bump,
`bridge.py backup` CLI, and the rollback script's backup-name guard.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Tally, fake_session, fresh_bridge

t = Tally()
bridge, root = fresh_bridge()


class Args:
    def __init__(self, keep=5):
        self.keep = keep


def md5(path):
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


# --- 1. backup：命名 + 内容与原文件一致 ---
rc = bridge.cmd_backup(Args(keep=5))
names = bridge.list_backups()
t.check("备份：返回 0", rc == 0, f"rc={rc}")
t.check("备份：正好 1 份", len(names) == 1, f"names={names}")
t.check("备份：名字是 YYYYMMDD_HHMM",
        bool(re.match(r"^bridge\.py\.bak\.\d{8}_\d{4}$", names[0])) if names else False,
        f"names={names}")
t.check("备份：内容与 bridge.py 一致",
        names and md5(os.path.join(root, names[0])) == md5(os.path.join(root, "bridge.py")))

# --- 2. prune：只留最近 N 份，别的文件不动（用第二份全新桥，避免 §1 的备份干扰） ---
bridge2, root2 = fresh_bridge()
for ts in ("20260101_0000", "20260102_0000", "20260103_0000", "20260104_0000",
           "20260105_0000", "20260106_0000", "20260107_0000"):
    open(os.path.join(root2, f"bridge.py.bak.{ts}"), "w").write("x")
open(os.path.join(root2, "bridge.py.bak.20261207"), "w").write("legacy")
open(os.path.join(root2, "notes.txt"), "w").write("unrelated")
removed = bridge2.prune_backups(keep=5)
kept = bridge2.list_backups()
t.check("清理：只留最近 5 份", len(kept) == 5, f"kept={kept}")
t.check("清理：留的是最新的 5 份",
        kept == [f"bridge.py.bak.2026010{d}_0000" for d in (3, 4, 5, 6, 7)],
        f"kept={kept}")
t.check("清理：删的是最旧的 2 份",
        removed == ["bridge.py.bak.20260101_0000", "bridge.py.bak.20260102_0000"],
        f"removed={removed}")
t.check("清理：旧式备份不动", os.path.exists(os.path.join(root2, "bridge.py.bak.20261207")))
t.check("清理：无关文件不动", os.path.exists(os.path.join(root2, "notes.txt")))
t.check("清理：keep=3 再剪一次只留 3 份",
        bridge2.prune_backups(keep=3) == ["bridge.py.bak.20260103_0000",
                                         "bridge.py.bak.20260104_0000"]
        and len(bridge2.list_backups()) == 3)

# --- 3. 同一分钟重复备份：加秒后缀，不覆盖上一份 ---
# 用 mock 固定时钟，彻底去掉跨分钟边界的 flake。
from unittest import mock as _mock
_real_strftime = time.strftime


def _fake_strftime(fmt, *a):
    if fmt == "%Y%m%d_%H%M":
        return "20261207_1200"
    if fmt == "%Y%m%d_%H%M%S":
        return "20261207_120000"
    return _real_strftime(fmt, *a)


open(os.path.join(root, "bridge.py.bak.20261207_1200"), "w").write("earlier-same-minute")
with _mock.patch("time.strftime", _fake_strftime):
    rc = bridge.cmd_backup(Args(keep=5))
names = bridge.list_backups()
t.check("同分钟：返回 0", rc == 0, f"rc={rc}")
t.check("同分钟：新备份带秒后缀",
        "bridge.py.bak.20261207_120000" in names, f"names={names}")
t.check("同分钟：上一份没被覆盖",
        open(os.path.join(root, "bridge.py.bak.20261207_1200")).read() == "earlier-same-minute")

# --- 4. serve 启动刷新 started_at（修 status 显示旧值） ---
bridge.atomic_write_json(bridge.SESSION_FILE, fake_session())
stale_state = {"started_at": int(time.time()) - 86400, "last_poll_ok_at": None,
               "last_poll_error": None, "last_poll_error_at": None,
               "last_send_ok_at": None, "last_send_error": None,
               "last_send_error_at": None, "stale_hits": 0, "stale_since": None}
bridge.atomic_write_json(bridge.SERVE_STATE_FILE, stale_state)


def boom(*a, **k):
    raise KeyboardInterrupt()


bridge.http_json = boom
before = int(time.time())
rc = bridge.cmd_serve(object())
after = int(time.time())
state = bridge.read_json(bridge.SERVE_STATE_FILE)
t.check("启动：serve 遇中断返回 0", rc == 0, f"rc={rc}")
t.check("启动：started_at 已刷新为本次",
        before <= state["started_at"] <= after,
        f"started_at={state['started_at']} now={before}")

# --- 5. 版本号 ---
t.check("版本：BOT_AGENT 已升到 1.2", bridge.BOT_AGENT == "jojo-wechat-bridge/1.2",
        f"BOT_AGENT={bridge.BOT_AGENT}")

# --- 6. backup 走 CLI ---
r = subprocess.run([sys.executable, os.path.join(root, "bridge.py"), "backup", "--keep", "5"],
                   capture_output=True, text=True, cwd=root)
try:
    out = json.loads(r.stdout.strip().splitlines()[-1])
except Exception:
    out = {}
t.check("CLI：backup 退出 0", r.returncode == 0, f"rc={r.returncode} out={r.stdout[:200]}")
t.check("CLI：输出 ok 且有备份名", out.get("ok") is True and out.get("backup", "").startswith("bridge.py.bak."),
        f"out={out}")

# --- 7. 回滚脚本的备份名守卫（只认时间戳命名） ---
# rollback_bridge.py 是部署工具，不在发布包里；仓库里没有它时跳过这 4 项，不计分。
_rb_candidates = [
    os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "..", "rollback_bridge.py")),
    os.path.expanduser("~/workspace/wechat-bridge/rollback_bridge.py"),
]
_rb_path = next((p for p in _rb_candidates if os.path.exists(p)), None)
if _rb_path:
    spec = importlib.util.spec_from_file_location("rollback_bridge", _rb_path)
    rb = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rb)
    t.check("回滚：认 YYYYMMDD_HHMM", bool(rb.BACKUP_RE.match("bridge.py.bak.20261207_1743")))
    t.check("回滚：认带秒的", bool(rb.BACKUP_RE.match("bridge.py.bak.20261207_174359")))
    t.check("回滚：拒旧式日期名", not rb.BACKUP_RE.match("bridge.py.bak.20261207"))
    t.check("回滚：拒随意名字", not rb.BACKUP_RE.match("bridge.py.bak.evil; rm -rf /"))
else:
    print("SKIP 回滚脚本检查：rollback_bridge.py 不在包内（部署工具，未发布）")

sys.exit(t.summary())
