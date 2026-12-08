#!/usr/bin/env python3
"""Review-fix tests (2026-12-07 用户只读复审加固).

Covers: §1 inbox 文件名不用上游 message_id；§2 全新目录 ensure_dirs；
§3 login 缺 qrcode 时返回 missing_dependency；§4 分段续发、任意段 uncertain、进度校验与 resend；
§5 backup --keep 0/-1 拒绝；§7 send-image（全部 mock，不碰网络）。
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import BRIDGE_SRC, Tally, fake_session, fresh_bridge, write_last_context

t = Tally()
TEXT3 = "A" * 2000 + "B" * 2000 + "C" * 1000  # 3 段：A/B/C


def bare_bridge():
    """空临时目录里的桥：不预建 state/inbox/outbox，模拟全新目录。"""
    d = tempfile.mkdtemp(prefix="btest-bare-")
    shutil.copy(BRIDGE_SRC, os.path.join(d, "bridge.py"))
    spec = importlib.util.spec_from_file_location("bridge_bare", os.path.join(d, "bridge.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, d


def make_fake_qrcode(saved):
    """假 qrcode 模块：QRCode().make_image().save(path) 会真实写一个文件。"""
    mod = types.ModuleType("qrcode")

    class FakeImage:
        def save(self, path):
            saved.append(path)
            with open(path, "wb") as f:
                f.write(b"FAKEPNG")

    class FakeQRCode:
        def __init__(self, border=0, box_size=0):
            self.data = None

        def add_data(self, data):
            self.data = data

        def make(self, fit=True):
            pass

        def make_image(self, fill_color="black", back_color="white"):
            return FakeImage()

    mod.QRCode = FakeQRCode
    return mod


class ScriptedHttp:
    """按顺序回答 http_json；每项是 ("ret", (status, payload)) 或 ("raise", exc)。
    记录每次 sendmessage 的 chunk 文本。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.chunks = []

    def __call__(self, method, url, headers, body=None, timeout=40):
        text = ""
        try:
            text = body["msg"]["item_list"][0]["text_item"]["text"]
        except Exception:
            pass
        self.calls.append((method, url, text))
        self.chunks.append(text)
        if not self.script:
            raise AssertionError("http_json 被多调了一次")
        kind, val = self.script.pop(0)
        if kind == "raise":
            raise val
        return val


def audit_events(bridge):
    if not os.path.exists(bridge.AUDIT_FILE):
        return []
    with open(bridge.AUDIT_FILE, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


# ================================================================ §1
bridge, root = fresh_bridge()
session = fake_session()


def _msg(mid, text="你好"):
    return {"message_type": 1, "from_user_id": "user1@im.wechat",
            "context_token": "ctx1", "message_id": mid,
            "create_time_ms": 1700000000000,
            "item_list": [{"type": 1, "text_item": {"text": text}}]}


for mid in ("../../evil-bridge-review-20261207",
            "/tmp/bridge-review-evil-20261207", "", 7535708207415568392):
    bridge.handle_message(session, _msg(mid))
names = sorted(os.listdir(bridge.INBOX))
t.check("§1：4 条消息都落进 INBOX", len(names) == 4, f"names={names}")
t.check("§1：文件名全是内部 uuid",
        all(re.fullmatch(r"[0-9a-f]{32}\.json", n) for n in names), f"names={names}")
recs = [bridge.read_json(os.path.join(bridge.INBOX, n)) for n in names]
mids = sorted(str(r["message_id"]) for r in recs)
t.check("§1：record 里 message_id 保持原值",
        mids == sorted(["../../evil-bridge-review-20261207",
                        "/tmp/bridge-review-evil-20261207", "", "7535708207415568392"]),
        f"mids={mids}")
t.check("§1：没写到 INBOX 外面",
        not os.path.exists("/tmp/evil-bridge-review-20261207.json")
        and not os.path.exists("/tmp/bridge-review-evil-20261207.json"))

# ================================================================ §2
bare, bare_root = bare_bridge()
t.check("§2：全新目录没有 state/", not os.path.exists(bare.STATE))
bare.ensure_dirs()
t.check("§2：ensure_dirs 建出 state/", os.path.isdir(bare.STATE))
t.check("§2：state/ 是 0700", stat.S_IMODE(os.stat(bare.STATE).st_mode) == 0o700,
        f"mode={oct(stat.S_IMODE(os.stat(bare.STATE).st_mode))}")
for sub in ("inbox", "outbox/pending", "outbox/sent", "outbox/dead"):
    t.check(f"§2：ensure_dirs 建出 {sub}", os.path.isdir(os.path.join(bare_root, sub)))

# 全新目录 login：mock 网络 + 假 qrcode，不断言扫码结果，只断言目录不再报错。
saved_png = []
_prev_qr = sys.modules.get("qrcode")
sys.modules["qrcode"] = make_fake_qrcode(saved_png)
try:
    bare.http_json = lambda method, url, headers, body=None, timeout=40: (
        200, {"qrcode": "qid1", "qrcode_img_content": "https://example.com/qr"})
    rc = bare.cmd_login(object())
finally:
    if _prev_qr is None:
        sys.modules.pop("qrcode", None)
    else:
        sys.modules["qrcode"] = _prev_qr
t.check("§2：全新目录 login 返回 0", rc == 0, f"rc={rc}")
t.check("§2：login 写了 pending_login.json", os.path.exists(bare.PENDING_LOGIN_FILE))
t.check("§2：login 写了 qrcode.png", os.path.exists(bare.QR_PNG))

# 全新目录 serve 启动：mock 网络立即中断，只断言不因缺目录报 FileNotFoundError。
bare.atomic_write_json(bare.SESSION_FILE, fake_session())
bare.http_json = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())
rc = bare.cmd_serve(object())
t.check("§2：全新目录 serve 启动不报 FileNotFoundError", rc == 0, f"rc={rc}")
t.check("§2：serve 写了 serve_state.json", os.path.exists(bare.SERVE_STATE_FILE))

# CLI 走 main()：ensure_dirs 在分发前跑，全新目录 status/backup 不崩。
bare2, bare2_root = bare_bridge()
r = subprocess.run([sys.executable, os.path.join(bare2_root, "bridge.py"), "status"],
                   capture_output=True, text=True, cwd=bare2_root)
t.check("§2：CLI status 在全新目录正常", r.returncode == 0 and "登录状态" in r.stdout,
        f"rc={r.returncode} out={r.stdout[:200]}")
r = subprocess.run([sys.executable, os.path.join(bare2_root, "bridge.py"), "backup", "--keep", "5"],
                   capture_output=True, text=True, cwd=bare2_root)
t.check("§2：CLI backup 在全新目录正常", r.returncode == 0,
        f"rc={r.returncode} out={r.stdout[:200]}")

# ================================================================ §3
bridge3, root3 = fresh_bridge()
bridge3.http_json = lambda method, url, headers, body=None, timeout=40: (
    200, {"qrcode": "qid1", "qrcode_img_content": "https://example.com/qr"})
_prev = sys.modules.get("qrcode", "ABSENT")
sys.modules["qrcode"] = None  # import qrcode 时抛 ImportError
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        rc = bridge3.cmd_login(object())
finally:
    if _prev == "ABSENT":
        sys.modules.pop("qrcode", None)
    else:
        sys.modules["qrcode"] = _prev
out = buf.getvalue()
t.check("§3：缺 qrcode 时 login 返回 2", rc == 2, f"rc={rc}")
t.check("§3：输出含 missing_dependency", "missing_dependency" in out, f"out={out[:200]}")
t.check("§3：没抛 traceback", "Traceback" not in out)

# ================================================================ §4
# --- 4a. send_message 单元：start_chunk 续发 / 中途失败 / 传输异常 ---
b4u, _ = fresh_bridge()
http_u = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (200, {"errcode": 0}))])
b4u.http_json = http_u
status, payload, confirmed = b4u.send_message(fake_session(), "u1", "ctx1", TEXT3, start_chunk=1)
t.check("§4：start_chunk=1 只发后两段", confirmed == 2 and len(http_u.chunks) == 2,
        f"confirmed={confirmed} n={len(http_u.chunks)}")
t.check("§4：start_chunk=1 发的是第 2、3 段", http_u.chunks == ["B" * 2000, "C" * 1000])

http_u2 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (500, {"errcode": -1}))])
b4u.http_json = http_u2
status, payload, confirmed = b4u.send_message(fake_session(), "u1", "ctx1", TEXT3)
t.check("§4：第二段 errcode 失败返回 confirmed=1", status == 500 and confirmed == 1,
        f"status={status} confirmed={confirmed}")

http_u3 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("raise", ConnectionError("timeout"))])
b4u.http_json = http_u3
try:
    b4u.send_message(fake_session(), "u1", "ctx1", TEXT3)
    raised = None
except b4u.SendChunkError as e:
    raised = e
t.check("§4：中段超时抛 SendChunkError",
        raised is not None and raised.confirmed == 1
        and raised.total_chunks == 3 and raised.chunk_index == 1,
        f"raised={raised}")

# --- 4b. flush_outbox：.json 文件分段续发（第 2 段 -14，次轮只发第 2 段起） ---
b4, r4 = fresh_bridge()
write_last_context(b4)
state4 = {"last_send_ok_at": None, "last_send_error": None, "last_send_error_at": None}
long_json = os.path.join(b4.OUT_PENDING, "long.json")
b4.atomic_write_json(long_json, {"text": TEXT3, "to_user_id": "user1@im.wechat",
                                 "context_token": "ctx1"})
http1 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (200, {"errcode": -14}))])
b4.http_json = http1
b4.flush_outbox(fake_session(), state4)
t.check("§4：json 首轮后文件留 pending", os.path.exists(long_json))
t.check("§4：json 首轮记 sent_chunks=1",
        b4.read_json(long_json).get("sent_chunks") == 1,
        f"obj={b4.read_json(long_json)}")
t.check("§4：json 首轮发了第 1、2 段", http1.chunks == ["A" * 2000, "B" * 2000])
b4._SEND_STALE_UNTIL = 0.0
http2 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (200, {"errcode": 0}))])
b4.http_json = http2
b4.flush_outbox(fake_session(), state4)
t.check("§4：json 次轮只发第 2、3 段", http2.chunks == ["B" * 2000, "C" * 1000],
        f"chunks={[len(c) for c in http2.chunks]}")
t.check("§4：json 次轮后文件进 sent",
        os.path.exists(os.path.join(b4.OUT_SENT, "long.json")))
t.check("§4：json 第 1 段全程只发一次",
        (http1.chunks + http2.chunks).count("A" * 2000) == 1)

# --- 4c. flush_outbox：.txt 文件 sidecar 进度同样生效 ---
long_txt = os.path.join(b4.OUT_PENDING, "long.txt")
with open(long_txt, "w", encoding="utf-8") as f:
    f.write(TEXT3)
http3 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (200, {"errcode": -14}))])
b4.http_json = http3
b4.flush_outbox(fake_session(), state4)
sidecar = long_txt + ".progress.json"
t.check("§4：txt 首轮 sidecar 记 sent_chunks=1",
        os.path.exists(sidecar) and b4.read_json(sidecar).get("sent_chunks") == 1)
b4._SEND_STALE_UNTIL = 0.0
http4 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (200, {"errcode": 0}))])
b4.http_json = http4
b4.flush_outbox(fake_session(), state4)
t.check("§4：txt 次轮后文件进 sent",
        os.path.exists(os.path.join(b4.OUT_SENT, "long.txt")))
t.check("§4：txt 成功后 sidecar 已删", not os.path.exists(sidecar))
t.check("§4：txt 次轮只发第 2、3 段", http4.chunks == ["B" * 2000, "C" * 1000])

# --- 4d. 最后一段超时进 uncertain、自动轮询跳过、resend 后续发 ---
u_json = os.path.join(b4.OUT_PENDING, "u.json")
b4.atomic_write_json(u_json, {"text": TEXT3, "to_user_id": "user1@im.wechat",
                              "context_token": "ctx1"})
http5 = ScriptedHttp([("ret", (200, {"errcode": 0})), ("ret", (200, {"errcode": 0})),
                      ("raise", ConnectionError("timeout"))])
b4.http_json = http5
b4.flush_outbox(fake_session(), state4)
t.check("§4：最后段超时记 send_uncertain",
        any(e["event"] == "send_uncertain" for e in audit_events(b4)))
t.check("§4：最后段超时写 uncertain 标记", os.path.exists(u_json + ".uncertain"))
t.check("§4：最后段超时留 pending 且 sent_chunks=2",
        os.path.exists(u_json) and b4.read_json(u_json).get("sent_chunks") == 2,
        f"obj={b4.read_json(u_json)}")
http6 = ScriptedHttp([("ret", (200, {"errcode": 0}))])
b4.http_json = http6
b4.flush_outbox(fake_session(), state4)
t.check("§4：uncertain 文件自动轮询跳过", len(http6.calls) == 0, f"calls={len(http6.calls)}")
t.check("§4：uncertain 文件仍在 pending", os.path.exists(u_json))


class _ResendArgs:
    file = "u.json"


t.check("§4：resend 清标记返回 0", b4.cmd_resend(_ResendArgs()) == 0)
t.check("§4：resend 后标记已清", not os.path.exists(u_json + ".uncertain"))
http7 = ScriptedHttp([("ret", (200, {"errcode": 0}))])
b4.http_json = http7
b4.flush_outbox(fake_session(), state4)
t.check("§4：resend 后只发最后一段进 sent",
        http7.chunks == ["C" * 1000]
        and os.path.exists(os.path.join(b4.OUT_SENT, "u.json")),
        f"chunks={[len(c) for c in http7.chunks]}")


class _ResendBadArgs:
    file = "../evil.json"


t.check("§4：resend 拒带路径的文件名", b4.cmd_resend(_ResendBadArgs()) == 2)


class _ResendMissingArgs:
    file = "no-such.json"


t.check("§4：resend 不存在的文件返回 2", b4.cmd_resend(_ResendMissingArgs()) == 2)

# --- 4e. 任意分段传输异常都暂停，避免中间段超时后静默重发 ---
b4e, _ = fresh_bridge()
write_last_context(b4e)
mid_path = os.path.join(b4e.OUT_PENDING, "mid-timeout.json")
b4e.atomic_write_json(mid_path, {"text": TEXT3, "to_user_id": "user1@im.wechat",
                                 "context_token": "ctx1"})
mid_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                         ("raise", ConnectionError("accepted but response lost"))])
b4e.http_json = mid_http
b4e.flush_outbox(fake_session())
t.check("§4：中段超时保留 pending", os.path.exists(mid_path))
t.check("§4：中段超时保留已确认进度=1",
        b4e.read_json(mid_path).get("sent_chunks") == 1)
t.check("§4：中段超时标记 uncertain", os.path.exists(mid_path + ".uncertain"))
retry_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                           ("ret", (200, {"errcode": 0}))])
b4e.http_json = retry_http
b4e.flush_outbox(fake_session())
t.check("§4：中段 uncertain 不会自动重试",
        len(retry_http.calls) == 0 and os.path.exists(mid_path))

class _ResendMidArgs:
    file = "mid-timeout.json"


t.check("§4：人工 resend 中段 uncertain 返回 0", b4e.cmd_resend(_ResendMidArgs()) == 0)
manual_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                            ("ret", (200, {"errcode": 0}))])
b4e.http_json = manual_http
b4e.flush_outbox(fake_session())
t.check("§4：人工 resend 从未确认的第 2 段继续",
        manual_http.chunks == ["B" * 2000, "C" * 1000]
        and os.path.exists(os.path.join(b4e.OUT_SENT, "mid-timeout.json")))

# --- 4f. 完成/损坏的进度不允许把 pending 消息静默归档 ---
b4f, _ = fresh_bridge()
write_last_context(b4f)
complete_path = os.path.join(b4f.OUT_PENDING, "complete.json")
b4f.atomic_write_json(complete_path, {"text": "未发送消息", "sent_chunks": 1})
complete_http = ScriptedHttp([])
b4f.http_json = complete_http
b4f.flush_outbox(fake_session())
t.check("§4：sent_chunks=总段数时不归档", os.path.exists(complete_path))
t.check("§4：sent_chunks=总段数时标记 uncertain",
        os.path.exists(complete_path + ".uncertain"))
t.check("§4：进度异常时不发请求", len(complete_http.calls) == 0)

class _ResendCompleteArgs:
    file = "complete.json"


t.check("§4：人工 resend 把完成进度回退到待确认的最后一段",
        b4f.cmd_resend(_ResendCompleteArgs()) == 0
        and b4f.read_json(complete_path).get("sent_chunks") == 0)
complete_retry = ScriptedHttp([("ret", (200, {"errcode": 0}))])
b4f.http_json = complete_retry
b4f.flush_outbox(fake_session())
t.check("§4：显式 resend 后消息才发送并归档",
        complete_retry.chunks == ["未发送消息"]
        and os.path.exists(os.path.join(b4f.OUT_SENT, "complete.json")))

for bad_progress in (-1, 2, True, "1", None):
    bad_bridge, _ = fresh_bridge()
    write_last_context(bad_bridge)
    bad_path = os.path.join(bad_bridge.OUT_PENDING, "bad.json")
    bad_bridge.atomic_write_json(bad_path, {"text": "待发", "sent_chunks": bad_progress})
    bad_http = ScriptedHttp([])
    bad_bridge.http_json = bad_http
    bad_bridge.flush_outbox(fake_session())
    t.check(f"§4：sent_chunks={bad_progress!r} 异常时保留并暂停",
            os.path.exists(bad_path) and os.path.exists(bad_path + ".uncertain")
            and not os.path.exists(os.path.join(bad_bridge.OUT_SENT, "bad.json"))
            and len(bad_http.calls) == 0)

sidecar_bridge, _ = fresh_bridge()
write_last_context(sidecar_bridge)
bad_txt = os.path.join(sidecar_bridge.OUT_PENDING, "bad-progress.txt")
with open(bad_txt, "w", encoding="utf-8") as f:
    f.write("待发")
sidecar_bridge.atomic_write_json(bad_txt + ".progress.json", {"sent_chunks": "bad"})
sidecar_http = ScriptedHttp([])
sidecar_bridge.http_json = sidecar_http
sidecar_bridge.flush_outbox(fake_session())
t.check("§4：损坏的 txt 进度 sidecar 保留消息并暂停",
        os.path.exists(bad_txt) and os.path.exists(bad_txt + ".uncertain")
        and len(sidecar_http.calls) == 0)

# --- 4g. 进度落盘失败时，uncertain 标记仍保存已确认段数供人工恢复 ---
b4g, _ = fresh_bridge()
write_last_context(b4g)
write_fail_path = os.path.join(b4g.OUT_PENDING, "write-fail.json")
b4g.atomic_write_json(write_fail_path, {"text": TEXT3})
real_write_progress = b4g._write_progress
b4g._write_progress = lambda *args: False
write_fail_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                                ("raise", ConnectionError("timeout"))])
b4g.http_json = write_fail_http
b4g.flush_outbox(fake_session())
try:
    uncertain_data = b4g.read_json(write_fail_path + ".uncertain")
except Exception:
    uncertain_data = {}
if not isinstance(uncertain_data, dict):
    uncertain_data = {}
t.check("§4：进度写入失败时 uncertain 标记保留已确认段数",
        uncertain_data.get("sent_chunks") == 1)
b4g._write_progress = real_write_progress

class _ResendWriteFailArgs:
    file = "write-fail.json"


t.check("§4：从 uncertain 标记恢复已确认进度",
        b4g.cmd_resend(_ResendWriteFailArgs()) == 0
        and b4g.read_json(write_fail_path).get("sent_chunks") == 1)
write_fail_retry = ScriptedHttp([("ret", (200, {"errcode": 0})),
                                 ("ret", (200, {"errcode": 0}))])
b4g.http_json = write_fail_retry
b4g.flush_outbox(fake_session())
t.check("§4：进度写入失败后的人工重发跳过已确认首段",
        write_fail_retry.chunks == ["B" * 2000, "C" * 1000])

# --- 4h. uncertain 标记无法落盘时停止 serve 的发送循环 ---
b4h, _ = fresh_bridge()
write_last_context(b4h)
marker_fail_path = os.path.join(b4h.OUT_PENDING, "marker-fail.json")
b4h.atomic_write_json(marker_fail_path, {"text": TEXT3})
real_atomic_write_json = b4h.atomic_write_json


def fail_uncertain_marker(path, obj):
    if path == marker_fail_path + ".uncertain":
        raise OSError("simulated marker write failure")
    return real_atomic_write_json(path, obj)


b4h.atomic_write_json = fail_uncertain_marker
marker_fail_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                                 ("raise", ConnectionError("timeout"))])
b4h.http_json = marker_fail_http
t.check("§4：uncertain 标记写失败时停止自动发送",
        b4h.flush_outbox(fake_session()) is False
        and os.path.exists(marker_fail_path)
        and not os.path.exists(os.path.join(b4h.OUT_SENT, "marker-fail.json")))

# --- 4i. -14/-2 后续段错误且进度写入失败时，保存 uncertain 以防重复发送 ---
for stale_code in (-14, -2):
    b4i, _ = fresh_bridge()
    write_last_context(b4i)
    stale_fail_path = os.path.join(b4i.OUT_PENDING, f"stale-progress-{stale_code}.json")
    b4i.atomic_write_json(stale_fail_path, {"text": TEXT3})
    real_write_progress = b4i._write_progress
    b4i._write_progress = lambda *args: False
    stale_fail_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                                    ("ret", (200, {"errcode": stale_code}))])
    b4i.http_json = stale_fail_http
    b4i.flush_outbox(fake_session())
    try:
        stale_marker = b4i.read_json(stale_fail_path + ".uncertain")
    except Exception:
        stale_marker = {}
    t.check(f"§4：errcode={stale_code} 且进度写失败时保留已确认段数",
            os.path.exists(stale_fail_path)
            and stale_marker.get("sent_chunks") == 1
            and stale_marker.get("total_chunks") == 3
            and stale_marker.get("progress_saved") is False)

    b4i._write_progress = real_write_progress
    b4i._SEND_STALE_UNTIL = 0.0
    auto_retry_http = ScriptedHttp([("ret", (200, {"errcode": 0}))] * 3)
    b4i.http_json = auto_retry_http
    b4i.flush_outbox(fake_session())
    t.check(f"§4：errcode={stale_code} 后不会自动重发已确认段",
            len(auto_retry_http.calls) == 0 and os.path.exists(stale_fail_path))

    class _ResendStaleArgs:
        file = f"stale-progress-{stale_code}.json"

    t.check(f"§4：errcode={stale_code} 可人工恢复已确认进度",
            b4i.cmd_resend(_ResendStaleArgs()) == 0
            and b4i.read_json(stale_fail_path).get("sent_chunks") == 1)
    manual_stale_http = ScriptedHttp([("ret", (200, {"errcode": 0})),
                                      ("ret", (200, {"errcode": 0}))])
    b4i.http_json = manual_stale_http
    b4i.flush_outbox(fake_session())
    t.check(f"§4：errcode={stale_code} 人工恢复只续发未确认段",
            manual_stale_http.chunks == ["B" * 2000, "C" * 1000]
            and os.path.exists(os.path.join(b4i.OUT_SENT, os.path.basename(stale_fail_path))))

# ================================================================ §5
b5, r5 = fresh_bridge()
for ts in ("20260101_0000", "20260102_0000", "20260103_0000"):
    open(os.path.join(r5, f"bridge.py.bak.{ts}"), "w").write("x")
before = sorted(b5.list_backups())
for keep in ("0", "-1"):
    r = subprocess.run([sys.executable, os.path.join(r5, "bridge.py"),
                        "backup", "--keep", keep],
                       capture_output=True, text=True, cwd=r5)
    t.check(f"§5：CLI --keep {keep} 退出码非 0", r.returncode != 0, f"rc={r.returncode}")
    t.check(f"§5：CLI --keep {keep} 不删备份", sorted(b5.list_backups()) == before)


class _KeepArgs:
    def __init__(self, keep):
        self.keep = keep


for keep in (0, -1):
    t.check(f"§5：cmd_backup keep={keep} 返回非 0", b5.cmd_backup(_KeepArgs(keep)) != 0)
    t.check(f"§5：cmd_backup keep={keep} 不删备份", sorted(b5.list_backups()) == before)
    try:
        b5.prune_backups(keep=keep)
        raised = False
    except ValueError:
        raised = True
    t.check(f"§5：prune_backups keep={keep} 抛 ValueError", raised)
    t.check(f"§5：prune_backups keep={keep} 不删备份", sorted(b5.list_backups()) == before)

# ================================================================ §7
b7, r7 = fresh_bridge()
b7.atomic_write_json(b7.SESSION_FILE, fake_session())
write_last_context(b7)
img = os.path.join(r7, "pic.jpg")
open(img, "wb").write(b"\xff\xd8\xff\xe0" + b"x" * 100)
b7.aes_ecb_encrypt = lambda key, data: b"ENCRYPTED"


class _FakeResp:
    def __init__(self, status=200, headers=None):
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeOpener:
    def __init__(self, headers=None):
        self.headers = headers or {}
        self.requests = []

    def open(self, req, timeout=60):
        self.requests.append(req)
        return _FakeResp(200, self.headers)


def _http7_factory(getupload_answer):
    calls = []

    def http7(method, url, headers, body=None, timeout=40):
        calls.append((method, url))
        if url.endswith("/ilink/bot/getuploadurl"):
            return getupload_answer
        if url.endswith("/ilink/bot/sendmessage"):
            return 200, {"errcode": 0}
        raise AssertionError(url)

    http7.calls = calls
    return http7


# A. getuploadurl 走 upload_full_url
http7a = _http7_factory((200, {"upload_full_url": "https://cdn.example/upload"}))
b7.http_json = http7a
op7a = _FakeOpener({"x-encrypted-param": "param123"})
b7.opener = lambda: op7a
status, payload = b7.send_image(fake_session(), "user1@im.wechat", "ctx1", img)
t.check("§7：upload_full_url 成功返回 200",
        status == 200 and payload.get("errcode") == 0, f"{status} {payload}")
t.check("§7：upload_full_url 走了 CDN 直传",
        bool(op7a.requests) and op7a.requests[0].full_url == "https://cdn.example/upload")
t.check("§7：成功路径调了 sendmessage",
        any(u.endswith("/ilink/bot/sendmessage") for _, u in http7a.calls))
t.check("§7：上传的是加密后数据",
        bool(op7a.requests) and op7a.requests[0].data == b"ENCRYPTED")

# B. getuploadurl 走 upload_param
http7b = _http7_factory((200, {"upload_param": "abc123"}))
b7.http_json = http7b
op7b = _FakeOpener({"x-encrypted-param": "p9"})
b7.opener = lambda: op7b
status, payload = b7.send_image(fake_session(), "user1@im.wechat", "ctx1", img)
t.check("§7：upload_param 成功", status == 200 and payload.get("errcode") == 0,
        f"{status} {payload}")
t.check("§7：upload_param 拼出 CDN 地址",
        bool(op7b.requests) and "novac2c.cdn.weixin.qq.com" in op7b.requests[0].full_url)

# C. getuploadurl 失败
b7.http_json = lambda *a, **k: (500, {"errcode": -1})
status, payload = b7.send_image(fake_session(), "user1@im.wechat", "ctx1", img)
t.check("§7：getuploadurl 失败 stage=getuploadurl",
        payload.get("stage") == "getuploadurl", f"{payload}")

# D. CDN 上传缺 x-encrypted-param
b7.http_json = _http7_factory((200, {"upload_full_url": "https://cdn.example/upload"}))
op7d = _FakeOpener({})
b7.opener = lambda: op7d
status, payload = b7.send_image(fake_session(), "user1@im.wechat", "ctx1", img)
t.check("§7：CDN 缺参 stage=cdn_upload", payload.get("stage") == "cdn_upload",
        f"{payload}")

# E. cmd_send_image
b7.http_json = _http7_factory((200, {"upload_full_url": "https://cdn.example/upload"}))
op7e = _FakeOpener({"x-encrypted-param": "param123"})
b7.opener = lambda: op7e


class _ImgArgs:
    file = img


t.check("§7：cmd_send_image 成功返回 0", b7.cmd_send_image(_ImgArgs()) == 0)
os.remove(b7.LAST_CONTEXT_FILE)
t.check("§7：无 context 时 cmd_send_image 返回 2", b7.cmd_send_image(_ImgArgs()) == 2)

sys.exit(t.summary())
