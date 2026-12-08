#!/usr/bin/env python3
"""Batch-1 behaviour tests (recreated 2026-12-07; the /tmp originals were lost
when /tmp was cleared — this copy lives in ~/workspace/wechat-bridge/tests/).

Fake session + stubbed send_message; no network. Covers: body validation,
stale retry table, send ok / reject-to-dead / -14 stays pending / -2 stays
pending / transport error stays pending / cmd_send guard.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Tally, fake_session, fresh_bridge, write_last_context

t = Tally()
bridge, root = fresh_bridge()
session = fake_session()
write_last_context(bridge)
state = {"last_send_ok_at": None, "last_send_error": None,
         "last_send_error_at": None}

calls = {"n": 0}
mode = {"send": "ok"}  # ok | reject | stale | context_stale | error


def fake_send(session, to_user, token, text, start_chunk=0):
    calls["n"] += 1
    if mode["send"] == "ok":
        return 200, {"errcode": 0}, 1
    if mode["send"] == "reject":
        return 500, {"errcode": -1}, 0
    if mode["send"] == "stale":
        return 200, {"errcode": -14}, 0
    if mode["send"] == "context_stale":
        return 200, {"errcode": -2}, 0
    raise ConnectionError("simulated network down")


bridge.send_message = fake_send


def write_pending(name, text):
    with open(os.path.join(bridge.OUT_PENDING, name), "w", encoding="utf-8") as f:
        f.write(text)


def audit_events():
    if not os.path.exists(bridge.AUDIT_FILE):
        return []
    with open(bridge.AUDIT_FILE, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


# --- 1. 正文校验 ---
t.check("空正文拒发", bridge.body_reject_reason("") == "empty")
t.check("空白正文拒发", bridge.body_reject_reason("  \n ") == "empty")
t.check("--key 形拒发", bridge.body_reject_reason("--key abc") == "leading-dashes")
t.check("--key 前有空格也拒发", bridge.body_reject_reason("  --token=x") == "leading-dashes")
t.check("--- 分隔线放行", bridge.body_reject_reason("---\n正文") is None)
t.check("正常消息放行", bridge.body_reject_reason("你好，今晚早点睡") is None)
t.check("行内 -- 不影响", bridge.body_reject_reason("你好 -- 明天见") is None)

# --- 2. -14 判定表 ---
t.check("第1-4次重试", all(bridge.stale_next_action(h)[0] == "retry" for h in (1, 2, 3, 4)))
t.check("第4次等60秒", bridge.stale_next_action(4) == ("retry", 60))
t.check("第5次认定过期", bridge.stale_next_action(5) == ("expired", 0))

# --- 3. 发送成功 ---
write_pending("001.txt", "你好")
t.check("成功：flush 返回 True", bridge.flush_outbox(session, state) is True)
t.check("成功：文件进 sent", os.path.exists(os.path.join(bridge.OUT_SENT, "001.txt")))
t.check("成功：审计记 send_ok", any(e["event"] == "send_ok" for e in audit_events()))
t.check("成功：state 记 last_send_ok_at", state["last_send_ok_at"] is not None)

# --- 4. 服务端拒绝进死信，不重发 ---
mode["send"] = "reject"
write_pending("002.txt", "会被拒的消息")
bridge.flush_outbox(session, state)
t.check("拒发：文件进 dead", len(os.listdir(bridge.OUT_DEAD)) == 1
        and os.listdir(bridge.OUT_DEAD)[0].endswith("002.txt"))
t.check("拒发：pending 已空", os.listdir(bridge.OUT_PENDING) == [])
t.check("拒发：审计记 send_dead", any(e["event"] == "send_dead" for e in audit_events()))

# --- 5. 正文校验拒发进死信 ---
mode["send"] = "ok"
write_pending("003.txt", "--key abc123")
bridge.flush_outbox(session, state)
t.check("校验：-- 开头进 dead", any(n.endswith("003.txt") for n in os.listdir(bridge.OUT_DEAD)))
t.check("校验：审计记 send_rejected", any(e["event"] == "send_rejected" for e in audit_events()))
t.check("校验：没调用发送", calls["n"] == 2, f"calls={calls['n']}")

# --- 6. -14：留 pending、不退出、60 秒内不再试 ---
mode["send"] = "stale"
write_pending("004.txt", "遇 -14 的消息")
before = calls["n"]
t.check("-14：flush 返回 True（不退出）", bridge.flush_outbox(session, state) is True)
t.check("-14：文件留 pending", os.path.exists(os.path.join(bridge.OUT_PENDING, "004.txt")))
t.check("-14：只试一次", calls["n"] == before + 1, f"calls={calls['n']}")
t.check("-14：审计记 send_stale", any(e["event"] == "send_stale" for e in audit_events()))
t.check("-14：60 秒内第二轮不再试", bridge.flush_outbox(session, state) is True and calls["n"] == before + 1)
bridge._SEND_STALE_UNTIL = 0.0  # 恢复，供下一测

# --- 6b. -2（context_token 过期，已证实）：与 -14 同路，留 pending、不进死信 ---
mode["send"] = "context_stale"
write_pending("006.txt", "遇 -2 的消息")
before = calls["n"]
t.check("-2：flush 返回 True（不退出）", bridge.flush_outbox(session, state) is True)
t.check("-2：文件留 pending", os.path.exists(os.path.join(bridge.OUT_PENDING, "006.txt")))
t.check("-2：文件没进 dead", not any(n.endswith("006.txt") for n in os.listdir(bridge.OUT_DEAD)))
t.check("-2：只试一次", calls["n"] == before + 1, f"calls={calls['n']}")
t.check("-2：审计记 send_stale 且 errcode=-2",
        any(e["event"] == "send_stale" and e.get("errcode") == -2 for e in audit_events()))
t.check("-2：60 秒内第二轮不再试", bridge.flush_outbox(session, state) is True and calls["n"] == before + 1)
bridge._SEND_STALE_UNTIL = 0.0  # 恢复，供下一测

# --- 7. 传输异常：留 pending、暂停自动重试，人工确认后续发 ---
mode["send"] = "error"
write_pending("005.txt", "网络断了的消息")
bridge.flush_outbox(session, state)
t.check("异常：文件留 pending", all(os.path.exists(os.path.join(bridge.OUT_PENDING, n))
                                    for n in ("004.txt", "005.txt", "006.txt")))
t.check("异常：005 标记 uncertain",
        os.path.exists(os.path.join(bridge.OUT_PENDING, "005.txt.uncertain")))
t.check("异常：审计记 send_uncertain",
        any(e["event"] == "send_uncertain" for e in audit_events()))
mode["send"] = "ok"
before = calls["n"]
bridge.flush_outbox(session, state)
t.check("异常恢复后：不会自动重发", calls["n"] == before
        and os.path.exists(os.path.join(bridge.OUT_PENDING, "005.txt")))


class ResendFile:
    def __init__(self, file):
        self.file = file


for name in ("004.txt", "005.txt", "006.txt"):
    t.check(f"人工确认：{name} 可解除 uncertain",
            bridge.cmd_resend(ResendFile(name)) == 0)
bridge.flush_outbox(session, state)
t.check("人工确认后：三条消息均发出",
        all(os.path.exists(os.path.join(bridge.OUT_SENT, n))
            for n in ("004.txt", "005.txt", "006.txt")))

# --- 8. cmd_send 守卫 ---
class Args:
    text = "--key abc"


t.check("cmd_send：-- 开头直接拒", bridge.cmd_send(Args()) == 2)


class Args2:
    text = "正常消息"


# 无 session 文件时应报“尚未登录”而不是发出去
t.check("cmd_send：无 session 不发送", bridge.cmd_send(Args2()) == 2)

sys.exit(t.summary())
