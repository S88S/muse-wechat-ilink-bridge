#!/usr/bin/env python3
"""微信 iLink / ClawBot 官方 Bot 通道桥接（纯出站长轮询，无入站监听）。

命令：
  login        申请登录二维码，图片存 state/qrcode.png
  wait-login   轮询扫码状态，confirmed 后把会话存 state/session.json
  serve        常驻：getupdates 收消息写入 inbox/，outbox/pending/ 的回复经 sendmessage 发出
  backup       留一份带时间戳的版本备份（bridge.py.bak.YYYYMMDD_HHMM），只保留最近 5 份
  send --text  用缓存的 context_token 发一条消息
  resend <文件> 清掉待发文件的 uncertain 标记，下一轮从已确认段数续发
  send-image   发一张图片（先收到过用户微信消息才能取 context_token）
  status       查看登录与运行状态（含健康自检：轮询/发送最近一次成功与失败、死信数）

凭证只存 state/session.json（0600），不进代码、不打日志。
第一批加固（2026-12-07）：-14 先等再重试（连续 5 次才认定真过期）；
发送被服务端拒绝进死信 outbox/dead/、不再盲重试；空正文或 -- 选项形正文拒发；
每次发送结果写 state/send_audit.jsonl，运行状态写 state/serve_state.json。
第二批加固（2026-12-07）：bridge.py backup 留带时间戳的版本备份（只保留最近 5 份）；
serve 启动时立即写 serve_state.json，status 的“serve 启动”不再显示旧值；
errcode -2 已证实是 context_token 过期（fresh-ctx 后 send_ok）。
"""
import argparse
import base64
import json
import os
import random
import re
import shutil
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, "state")
INBOX = os.path.join(ROOT, "inbox")
OUT_PENDING = os.path.join(ROOT, "outbox", "pending")
OUT_SENT = os.path.join(ROOT, "outbox", "sent")
SESSION_FILE = os.path.join(STATE, "session.json")
PENDING_LOGIN_FILE = os.path.join(STATE, "pending_login.json")
QR_PNG = os.path.join(STATE, "qrcode.png")
LAST_CONTEXT_FILE = os.path.join(STATE, "last_context.json")
SYNC_BUF_FILE = os.path.join(STATE, "sync_buf.txt")
NEEDS_RELOGIN_FILE = os.path.join(STATE, "NEEDS_RELOGIN")
PID_FILE = os.path.join(STATE, "serve.pid")
OUT_DEAD = os.path.join(ROOT, "outbox", "dead")
AUDIT_FILE = os.path.join(STATE, "send_audit.jsonl")
SERVE_STATE_FILE = os.path.join(STATE, "serve_state.json")
STALE_FILE = os.path.join(STATE, "token_stale.json")

DEFAULT_BASE = "https://ilinkai.weixin.qq.com"
APP_ID = "bot"
CLIENT_VERSION = 132102            # 2.4.6 -> (2<<16)|(4<<8)|6
CHANNEL_VERSION = "2.4.6"
BOT_AGENT = "jojo-wechat-bridge/1.2"
SESSION_EXPIRED = -14
CONTEXT_STALE = -2           # sendmessage 回 -2 = context_token 过期，已证实
                             # （2026-12-07：fresh-ctx 后 send_ok）；按过期处理，
                             # 留 pending 等新 context（与 -14 同路）。
TOKEN_STALE_MAX_HITS = 5       # -14 连续 5 次仍不好，才认定 token 真过期
TOKEN_STALE_WAIT_SECS = 60     # 每次 -14 后先等 60 秒再重试
_SEND_STALE_UNTIL = 0.0        # 发送侧遇 -14 后，60 秒内不再尝试发送（等轮询侧判定）


def ensure_dirs():
    """建好运行目录：全新目录首次 login/serve 不因缺目录而 FileNotFoundError。
    state/ 0700，其余默认权限。只在 main() 里调，不要在 import 时建目录。"""
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    try:
        os.chmod(STATE, 0o700)
    except Exception:
        pass
    for d in (INBOX, OUT_PENDING, OUT_SENT, OUT_DEAD):
        os.makedirs(d, exist_ok=True)


def log(msg):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def atomic_write(path, text, mode=0o600):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def atomic_write_json(path, obj):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=1))


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def random_uin():
    return base64.b64encode(str(random.getrandbits(32)).encode()).decode()


def base_headers():
    return {
        "iLink-App-Id": APP_ID,
        "iLink-App-ClientVersion": str(CLIENT_VERSION),
    }


def login_headers():
    h = base_headers()
    h["AuthorizationType"] = "ilink_bot_token"
    h["X-WECHAT-UIN"] = random_uin()
    return h


def authed_headers(token):
    h = login_headers()
    h["Authorization"] = "Bearer " + token
    return h


USER_AGENT = "wechat-bridge/1.0 (python-urllib)"


def opener():
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    proxies = {k: v for k, v in urllib.request.getproxies().items()
               if k in ("http", "https")}
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(proxies),
        urllib.request.HTTPSHandler(context=ctx),
    )


def http_json(method, url, headers, body=None, timeout=40):
    hdrs = dict(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    hdrs.setdefault("User-Agent", USER_AGENT)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with opener().open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except Exception:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw) if raw else {}
        except Exception:
            return e.code, {"raw": raw}


def base_info():
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def load_session():
    if not os.path.exists(SESSION_FILE):
        return None
    return read_json(SESSION_FILE)


def errcode_of(payload):
    for key in ("errcode", "ret"):
        v = payload.get(key)
        if isinstance(v, int):
            return v
    return 0


def audit_send(record):
    """发送审计：每次发送的结果（成功/死信/拒发/异常）追加一行 JSON 到 send_audit.jsonl。"""
    try:
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()), **record}, ensure_ascii=False) + "\n")
    except Exception as e:
        log(f"审计写入失败：{e}")


def body_reject_reason(text):
    """正文校验：空正文拒发；以 -- 加字母开头（形如命令行选项，多半是占位符泄漏）拒发。

    注意：单独的 --- 分隔线不在此列，只有 -- 后紧跟字母才算选项形。
    """
    if not text.strip():
        return "empty"
    stripped = text.lstrip()
    if len(stripped) >= 3 and stripped.startswith("--") and stripped[2].isalpha():
        return "leading-dashes"
    return None


def dead_letter(path, name, reason):
    """把发不出去的文件移进死信目录，不再自动重发；返回死信路径。"""
    os.makedirs(OUT_DEAD, exist_ok=True)
    dest = os.path.join(OUT_DEAD, time.strftime("%Y%m%d_%H%M%S_") + name)
    os.replace(path, dest)
    return dest


# ---------------------------------------------------------------- backup
# 第二批加固：部署前留带时间戳的版本备份，只保留最近 BACKUP_KEEP 份。
# 备份与 bridge.py 同目录；时间戳用 UTC，与死信文件名保持一致。
# 2026-12-07 之前的旧备份 bridge.py.bak.20261207（只有日期、无时间）
# 不属于本命名，不会被 prune 删掉，特意留着。
BACKUP_PREFIX = "bridge.py.bak."
BACKUP_KEEP = 5
BACKUP_TS_RE = re.compile(r"^bridge\.py\.bak\.\d{8}_\d{4}(\d{2})?$")


def list_backups():
    """列出带时间戳的 bridge.py 备份（bridge.py.bak.YYYYMMDD_HHMM），按时间升序。"""
    return sorted(n for n in os.listdir(ROOT) if BACKUP_TS_RE.match(n))


def prune_backups(keep=BACKUP_KEEP):
    """只保留最近 keep 份备份，删掉更旧的；返回删掉的名单。

    只动 BACKUP_TS_RE 命名的文件，其他文件（包括旧式 bridge.py.bak.20261207）一律不动。
    keep < 1 直接抛错：--keep 0 会删光备份是事故，不是功能。
    """
    if keep < 1:
        raise ValueError("keep 必须 >= 1")
    backups = list_backups()
    doomed = backups[:-keep] if keep > 0 else backups
    removed = []
    for name in doomed:
        try:
            os.remove(os.path.join(ROOT, name))
            removed.append(name)
        except Exception as e:
            log(f"清理旧备份失败 {name}：{e}")
    return removed


def cmd_backup(args):
    """部署前留一份带时间戳的版本备份，并只保留最近 keep 份。

    同一分钟内重复备份时加秒后缀，避免覆盖上一份。
    keep < 1 直接拒绝（不备份、不清理），退出码 2。
    """
    keep = getattr(args, "keep", BACKUP_KEEP)
    if keep < 1:
        print(json.dumps({"ok": False, "error": "invalid_keep", "keep": keep},
                         ensure_ascii=False))
        return 2
    ts = time.strftime("%Y%m%d_%H%M", time.gmtime())
    name = BACKUP_PREFIX + ts
    if os.path.exists(os.path.join(ROOT, name)):
        name = BACKUP_PREFIX + time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    dest = os.path.join(ROOT, name)
    shutil.copyfile(os.path.join(ROOT, "bridge.py"), dest)
    os.chmod(dest, 0o644)
    removed = prune_backups(keep)
    print(json.dumps({"ok": True, "backup": name, "kept": list_backups(),
                      "removed": removed}, ensure_ascii=False))
    return 0


def stale_next_action(stale_hits):
    """第 stale_hits 次连续 -14 之后怎么办：前 4 次先等 60 秒重试，第 5 次认定真过期。"""
    if stale_hits < TOKEN_STALE_MAX_HITS:
        return "retry", TOKEN_STALE_WAIT_SECS
    return "expired", 0


# ---------------------------------------------------------------- login

def cmd_login(_args):
    url = DEFAULT_BASE + "/ilink/bot/get_bot_qrcode?bot_type=3"
    status, payload = http_json("POST", url, login_headers(),
                                body={"local_token_list": []}, timeout=20)
    if status != 200 or not payload.get("qrcode"):
        print(json.dumps({"ok": False, "http": status, "payload": payload},
                         ensure_ascii=False))
        return 1
    atomic_write_json(PENDING_LOGIN_FILE,
                      {"qrcode": payload["qrcode"], "created_at": int(time.time())})
    img = payload.get("qrcode_img_content") or ""
    try:
        import qrcode  # venv: qrcode + pillow（见 requirements.txt，一次性）
    except ImportError:
        print(json.dumps({"ok": False, "error": "missing_dependency",
                          "hint": "pip install -r requirements.txt"}, ensure_ascii=False))
        return 2
    qr = qrcode.QRCode(border=2, box_size=10)
    qr.add_data(img)
    qr.make(fit=True)
    qr.make_image(fill_color="black", back_color="white").save(QR_PNG)
    print(json.dumps({"ok": True, "qrcode_png": QR_PNG,
                      "img_content_is_url": img.startswith("http")},
                     ensure_ascii=False))
    return 0


def cmd_wait_login(args):
    if not os.path.exists(PENDING_LOGIN_FILE):
        print("没有待确认的二维码，请先运行 login")
        return 2
    qrcode_id = read_json(PENDING_LOGIN_FILE)["qrcode"]
    host = DEFAULT_BASE
    deadline = time.time() + args.timeout
    last_status = None
    while time.time() < deadline:
        url = (host + "/ilink/bot/get_qrcode_status?qrcode="
               + urllib.parse.quote(qrcode_id, safe=""))
        try:
            status, payload = http_json("GET", url, base_headers(), timeout=40)
        except Exception as e:
            log(f"轮询异常：{type(e).__name__}，重试")
            time.sleep(2)
            continue
        st = payload.get("status")
        if st != last_status:
            log(f"扫码状态：{st}")
            last_status = st
        if st == "confirmed":
            session = {
                "bot_token": payload["bot_token"],
                "baseurl": payload.get("baseurl") or DEFAULT_BASE,
                "ilink_bot_id": payload.get("ilink_bot_id"),
                "ilink_user_id": payload.get("ilink_user_id"),
                "saved_at": int(time.time()),
            }
            atomic_write_json(SESSION_FILE, session)
            for p in (PENDING_LOGIN_FILE, NEEDS_RELOGIN_FILE):
                if os.path.exists(p):
                    os.remove(p)
            print(json.dumps({"ok": True, "ilink_bot_id": session["ilink_bot_id"],
                              "ilink_user_id": session["ilink_user_id"]},
                             ensure_ascii=False))
            return 0
        if st == "scaned_but_redirect" and payload.get("redirect_host"):
            host = "https://" + payload["redirect_host"]
            continue
        if st == "expired":
            print("二维码已过期，请重新运行 login")
            return 3
        # wait / scaned -> 继续长轮询
    print("等待扫码超时，请重新运行 login")
    return 4


# ---------------------------------------------------------------- send

def send_message(session, to_user_id, context_token, text, start_chunk=0):
    """按官方口径发一条文本；长文本分段。返回 (http_status, payload, chunks_confirmed)。
    chunks_confirmed 是本次调用从 start_chunk 起确认已送达的段数。
    传输层异常时抛 SendChunkError，携带已确认段数与失败段下标。"""
    base = (session.get("baseurl") or DEFAULT_BASE).rstrip("/")
    indices = list(range(0, max(len(text), 1), 2000))
    total = len(indices)
    confirmed = 0
    result = (0, {})
    for pos in range(start_chunk, total):
        i = indices[pos]
        chunk = text[i:i + 2000] or text
        try:
            body = {
                "msg": {
                    "from_user_id": "",
                    "to_user_id": to_user_id,
                    "client_id": uuid.uuid4().hex,
                    "message_type": 2,
                    "message_state": 2,
                    "context_token": context_token,
                    "item_list": [{"type": 1, "text_item": {"text": chunk}}],
                },
                "base_info": base_info(),
            }
            result = http_json("POST", base + "/ilink/bot/sendmessage",
                               authed_headers(session["bot_token"]),
                               body=body, timeout=20)
            if result[0] != 200 or errcode_of(result[1]) != 0:
                break
            confirmed += 1
        except Exception:
            raise SendChunkError(confirmed, total, pos)
    return result[0], result[1], confirmed


class SendChunkError(Exception):
    """send_message 传输层异常：携带已确认段数与失败段下标。

    失败段是否被服务端接收未知；调用方记录此前已确认的段数，
    将整条消息标 uncertain 并等待人工 resend，避免自动重发造成重复。"""

    def __init__(self, confirmed, total_chunks, chunk_index):
        super().__init__(f"chunk {chunk_index}/{total_chunks} 传输异常")
        self.confirmed = confirmed
        self.total_chunks = total_chunks
        self.chunk_index = chunk_index


def aes_ecb_encrypt(key, data):
    """AES-128-ECB + PKCS7。依次尝试 cryptography / pycryptodome / openssl。"""
    pad = 16 - (len(data) % 16)
    data = data + bytes([pad]) * pad
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(data) + enc.finalize()
    except ImportError:
        pass
    try:
        from Crypto.Cipher import AES
        return AES.new(key, AES.MODE_ECB).encrypt(data)
    except ImportError:
        pass
    import subprocess
    p = subprocess.run(
        ["openssl", "enc", "-aes-128-ecb", "-K", key.hex(), "-nopad"],
        input=data, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError("openssl encrypt failed: " + p.stderr.decode("utf-8", "replace"))
    return p.stdout


def send_image(session, to_user_id, context_token, path):
    """走 CDN 媒体协议发一张图片：getuploadurl -> AES 加密 -> CDN 上传 -> sendmessage。"""
    import hashlib
    base = (session.get("baseurl") or DEFAULT_BASE).rstrip("/")
    with open(path, "rb") as f:
        raw = f.read()
    aeskey = os.urandom(16)
    filekey = os.urandom(16).hex()
    padded_size = ((len(raw) + 1 + 15) // 16) * 16
    body = {
        "filekey": filekey,
        "media_type": 1,
        "to_user_id": to_user_id,
        "rawsize": len(raw),
        "rawfilemd5": hashlib.md5(raw).hexdigest(),
        "filesize": padded_size,
        "no_need_thumb": True,
        "aeskey": aeskey.hex(),
        "base_info": base_info(),
    }
    status, payload = http_json("POST", base + "/ilink/bot/getuploadurl",
                                authed_headers(session["bot_token"]),
                                body=body, timeout=20)
    if status != 200 or not (payload.get("upload_param") or payload.get("upload_full_url")):
        return status, {"stage": "getuploadurl", "payload": payload}
    encrypted = aes_ecb_encrypt(aeskey, raw)
    if payload.get("upload_full_url"):
        up_url = payload["upload_full_url"]
    else:
        up_url = ("https://novac2c.cdn.weixin.qq.com/c2c/upload?encrypted_query_param="
                  + urllib.parse.quote(payload["upload_param"], safe="")
                  + "&filekey=" + filekey)
    req = urllib.request.Request(up_url, data=encrypted, method="POST",
                                 headers={"Content-Type": "application/octet-stream",
                                          "User-Agent": USER_AGENT})
    try:
        with opener().open(req, timeout=60) as resp:
            download_param = resp.headers.get("x-encrypted-param")
            up_status = resp.status
    except urllib.error.HTTPError as e:
        return e.code, {"stage": "cdn_upload",
                        "error": e.headers.get("x-error-message") if e.headers else None}
    if not download_param:
        return up_status, {"stage": "cdn_upload", "error": "missing x-encrypted-param"}
    msg_body = {
        "msg": {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": uuid.uuid4().hex,
            "message_type": 2,
            "message_state": 2,
            "context_token": context_token,
            "item_list": [{
                "type": 2,
                "image_item": {
                    "media": {
                        "encrypt_query_param": download_param,
                        "aes_key": base64.b64encode(aeskey).decode(),
                        "encrypt_type": 1,
                    },
                    "mid_size": len(encrypted),
                },
            }],
        },
        "base_info": base_info(),
    }
    return http_json("POST", base + "/ilink/bot/sendmessage",
                     authed_headers(session["bot_token"]), body=msg_body, timeout=20)


def cmd_send_image(args):
    session = load_session()
    if not session:
        print("尚未登录，请先 login + wait-login")
        return 2
    if not os.path.exists(LAST_CONTEXT_FILE):
        print("还没有收到过你的微信消息：先在微信里给这个 bot 发一句话，我才能回图。")
        return 2
    ctx = read_json(LAST_CONTEXT_FILE)
    status, payload = send_image(session, ctx["from_user_id"],
                                 ctx["context_token"], args.file)
    print(json.dumps({"http": status, "payload": payload}, ensure_ascii=False))
    return 0 if status == 200 and errcode_of(payload) == 0 else 1


def cmd_send(args):
    reason = body_reject_reason(args.text)
    if reason:
        audit_send({"event": "send_rejected", "via": "cmd_send", "reason": reason})
        print(json.dumps({"ok": False, "rejected": reason}, ensure_ascii=False))
        return 2
    session = load_session()
    if not session:
        print("尚未登录，请先 login + wait-login")
        return 2
    if not os.path.exists(LAST_CONTEXT_FILE):
        print("还没有收到过你的微信消息：先在微信里给这个 bot 发一句话，我才能用它的 context_token 回你。")
        return 2
    ctx = read_json(LAST_CONTEXT_FILE)
    status, payload, _confirmed = send_message(session, ctx["from_user_id"],
                                               ctx["context_token"], args.text)
    ok = status == 200 and errcode_of(payload) == 0
    audit_send({"event": "send_manual", "chars": len(args.text),
                "http": status, "errcode": errcode_of(payload),
                "result": "ok" if ok else "failed"})
    print(json.dumps({"http": status, "payload": payload}, ensure_ascii=False))
    return 0 if ok else 1


# ---------------------------------------------------------------- serve

def mark_needs_relogin(reason):
    atomic_write(NEEDS_RELOGIN_FILE,
                 f"{time.strftime('%Y-%m-%d %H:%M:%S')} {reason}\n")
    if os.path.exists(STALE_FILE):
        os.remove(STALE_FILE)
    log(f"bot_token 已失效（{reason}），已写 NEEDS_RELOGIN 标记，需要重新扫码登录")


def _progress_path(path):
    return path + ".progress.json"


def _uncertain_path(path):
    return path + ".uncertain"


def _read_progress(path, obj, total_chunks, allow_complete=False):
    """读取并校验已确认段数；异常进度不能安全续发或归档。"""
    if obj is not None:
        if not isinstance(obj, dict):
            raise ValueError("消息 JSON 顶层必须是对象")
        value = obj.get("sent_chunks", 0)
    else:
        ppath = _progress_path(path)
        if not os.path.exists(ppath):
            return 0
        try:
            progress = read_json(ppath)
        except Exception as e:
            raise ValueError("进度 sidecar 无法解析") from e
        if not isinstance(progress, dict) or "sent_chunks" not in progress:
            raise ValueError("进度 sidecar 缺少 sent_chunks")
        value = progress["sent_chunks"]
    if type(value) is not int:
        raise ValueError("sent_chunks 必须是整数")
    max_value = total_chunks if allow_complete else total_chunks - 1
    if value < 0 or value > max_value:
        raise ValueError("sent_chunks 超出待发消息的有效范围")
    return value


def _write_progress(path, obj, sent_chunks):
    """持久化已确认段数；返回是否写入成功。"""
    try:
        if obj is not None:
            obj["sent_chunks"] = sent_chunks
            atomic_write_json(path, obj)
        else:
            atomic_write_json(_progress_path(path), {"sent_chunks": sent_chunks})
    except Exception as e:
        log(f"写发送进度失败 {os.path.basename(path)}：{e}")
        return False
    return True


def _write_uncertain(path, reason, sent_chunks=None, total_chunks=None,
                     failed_chunk=None, progress_saved=None):
    """写入暂停标记，并保留恢复所需的已确认段数。"""
    marker = {"at": int(time.time()), "reason": reason}
    if sent_chunks is not None:
        marker["sent_chunks"] = sent_chunks
    if total_chunks is not None:
        marker["total_chunks"] = total_chunks
    if failed_chunk is not None:
        marker["failed_chunk"] = failed_chunk
    if progress_saved is not None:
        marker["progress_saved"] = progress_saved
    try:
        atomic_write_json(_uncertain_path(path), marker)
        return True
    except Exception as e:
        log(f"写 uncertain 标记失败 {os.path.basename(path)}：{e}；请先停止 serve 并检查待发消息")
        return False


def _clear_progress(path):
    """发送成功/进死信后清 .txt 的 sidecar（.json 的 sent_chunks 字段随文件走，不用清）。"""
    ppath = _progress_path(path)
    if os.path.exists(ppath):
        try:
            os.remove(ppath)
        except Exception:
            pass


def flush_outbox(session, serve_state=None):
    """发 outbox/pending 里的待发消息。返回 True 继续服务（发送侧 -14 不再直接退出，
    是否真过期由轮询侧的连续 -14 判定；服务端拒绝的进死信，不再盲重试）。
    长消息分段续发：已确认的段记进度。任何分段传输异常的接收状态都未知，
    标 uncertain 并等待人工 resend，避免自动重发造成重复。"""
    global _SEND_STALE_UNTIL
    if time.time() < _SEND_STALE_UNTIL:
        return True
    if not os.path.exists(LAST_CONTEXT_FILE):
        return True
    ctx = read_json(LAST_CONTEXT_FILE)
    for name in sorted(os.listdir(OUT_PENDING)):
        path = os.path.join(OUT_PENDING, name)
        if not os.path.isfile(path):
            continue
        if name.endswith(".progress.json") or name.endswith(".uncertain"):
            continue  # 进度 sidecar / uncertain 标记不是待发消息
        if os.path.exists(_uncertain_path(path)):
            # 上次最后一段超时，到没到未知：停下来等人工确认，不再自动重试。
            continue
        obj = None
        try:
            if name.endswith(".json"):
                obj = read_json(path)
                text = obj.get("text", "")
                to_user = obj.get("to_user_id") or ctx["from_user_id"]
                token = obj.get("context_token") or ctx["context_token"]
            else:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                to_user, token = ctx["from_user_id"], ctx["context_token"]
        except Exception as e:
            log(f"outbox 读取失败 {name}：{e}")
            continue
        total_chunks = len(list(range(0, max(len(text), 1), 2000)))
        try:
            sent_chunks = _read_progress(path, obj, total_chunks)
        except ValueError as e:
            audit_send({"event": "send_progress_invalid", "name": name,
                        "result": "uncertain", "error": str(e)})
            if not _write_uncertain(path, "invalid_progress", total_chunks=total_chunks):
                return False
            log(f"outbox 进度无效 {name}：{e}；消息保留 pending 并暂停，修正进度后再 resend")
            continue
        reason = body_reject_reason(text)
        if reason:
            dest = dead_letter(path, name, reason)
            _clear_progress(path)
            audit_send({"event": "send_rejected", "name": name, "reason": reason,
                        "dead": os.path.basename(dest)})
            log(f"outbox 正文校验未过 {name}（{reason}），已进死信，不发送")
            continue
        try:
            status, payload, confirmed = send_message(session, to_user, token, text,
                                                      start_chunk=sent_chunks)
        except SendChunkError as e:
            done = sent_chunks + e.confirmed
            progress_saved = _write_progress(path, obj, done)
            audit_send({"event": "send_uncertain", "name": name, "chars": len(text),
                        "sent_chunks": done, "total_chunks": e.total_chunks,
                        "failed_chunk": e.chunk_index + 1,
                        "progress_saved": progress_saved, "result": "uncertain"})
            if not _write_uncertain(path, "send_chunk_timeout", sent_chunks=done,
                                    total_chunks=e.total_chunks,
                                    failed_chunk=e.chunk_index + 1,
                                    progress_saved=progress_saved):
                return False
            log(f"outbox 第 {e.chunk_index + 1}/{e.total_chunks} 段传输异常 {name}："
                f"已确认 {done} 段，失败段可能已被服务端接收；标 uncertain，"
                f"等待人工 resend，不自动重试")
            continue
        except Exception as e:
            # 未预期的发送异常也按不确定处理，避免重复；进度无法确认时不自动重试。
            progress_saved = _write_progress(path, obj, sent_chunks)
            audit_send({"event": "send_uncertain", "name": name, "chars": len(text),
                        "sent_chunks": sent_chunks, "total_chunks": total_chunks,
                        "error": type(e).__name__, "progress_saved": progress_saved,
                        "result": "uncertain"})
            if not _write_uncertain(path, "send_exception", sent_chunks=sent_chunks,
                                    total_chunks=total_chunks,
                                    progress_saved=progress_saved):
                return False
            log(f"outbox 发送异常 {name}：{type(e).__name__}，服务端接收状态未知；"
                f"已标 uncertain，等待人工检查，不自动重试")
            continue
        # 成功 = HTTP 200 且正文 errcode 为 0；200 但 errcode 非 0（如 -14）不算成功。
        code = errcode_of(payload)
        if status == 200 and code == 0:
            os.replace(path, os.path.join(OUT_SENT, name))
            _clear_progress(path)
            if serve_state is not None:
                serve_state["last_send_ok_at"] = int(time.time())
                serve_state["last_send_error"] = None
            audit_send({"event": "send_ok", "name": name, "chars": len(text),
                        "http": status, "result": "ok"})
            log(f"outbox 已发送：{name}（{len(text)} 字）")
        elif code == SESSION_EXPIRED or code == CONTEXT_STALE:
            done = sent_chunks + confirmed
            progress_saved = _write_progress(path, obj, done)
            progress_uncertain = not progress_saved and done > 0
            if progress_uncertain:
                audit_send({"event": "send_uncertain", "name": name, "chars": len(text),
                            "sent_chunks": done, "total_chunks": total_chunks,
                            "failed_chunk": done + 1, "errcode": code,
                            "progress_saved": False, "result": "uncertain"})
                if not _write_uncertain(path, "stale_progress_write_failed",
                                        sent_chunks=done, total_chunks=total_chunks,
                                        failed_chunk=done + 1, progress_saved=False):
                    return False
            _SEND_STALE_UNTIL = time.time() + TOKEN_STALE_WAIT_SECS
            if serve_state is not None:
                serve_state["last_send_error"] = f"token_stale({code})"
                serve_state["last_send_error_at"] = int(time.time())
            audit_send({"event": "send_stale", "name": name, "chars": len(text),
                        "http": status, "errcode": code, "sent_chunks": done,
                        "total_chunks": total_chunks, "progress_saved": progress_saved,
                        "result": "uncertain" if progress_uncertain else "left-pending"})
            if progress_uncertain:
                log(f"outbox 发送遇 errcode={code}（{name}）：已确认 {done} 段但进度写入失败，"
                    f"已标 uncertain，需人工核对后 resend；轮询侧稍后再判定 token 状态")
            else:
                log(f"outbox 发送遇 errcode={code}（{name}）：疑似 token 暂时失效，消息留 pending，"
                    f"{TOKEN_STALE_WAIT_SECS}s 内不再尝试发送，是否真过期由轮询侧判定")
            return True
        else:
            dest = dead_letter(path, name, f"http={status} errcode={errcode_of(payload)}")
            _clear_progress(path)
            if serve_state is not None:
                serve_state["last_send_error"] = f"http={status} errcode={errcode_of(payload)}"
                serve_state["last_send_error_at"] = int(time.time())
            audit_send({"event": "send_dead", "name": name, "chars": len(text),
                        "http": status, "errcode": errcode_of(payload),
                        "dead": os.path.basename(dest), "result": "dead"})
            log(f"outbox 发送被拒 {name}：http={status} errcode={errcode_of(payload)}，"
                f"已进死信 {os.path.basename(dest)}，不再重发")
    return True


def cmd_resend(args):
    """清掉指定待发文件的 uncertain 标记，保留已确认进度，下一轮正常续发。
    只接受 outbox/pending 里的裸文件名，不接受路径，防止写到外面。"""
    name = args.file
    if not name or os.path.basename(name) != name or name in (".", ".."):
        print(json.dumps({"ok": False, "error": "invalid_name", "file": name},
                         ensure_ascii=False))
        return 2
    path = os.path.join(OUT_PENDING, name)
    if not os.path.isfile(path):
        print(json.dumps({"ok": False, "error": "not_found", "file": name},
                         ensure_ascii=False))
        return 2
    marker = _uncertain_path(path)
    cleared = os.path.exists(marker)
    progress_adjusted = False
    if cleared:
        try:
            if name.endswith(".json"):
                obj = read_json(path)
                if not isinstance(obj, dict):
                    raise ValueError("消息 JSON 顶层必须是对象")
                text = obj.get("text", "")
            else:
                obj = None
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            if not isinstance(text, str):
                raise ValueError("待发正文必须是字符串")
            total_chunks = len(list(range(0, max(len(text), 1), 2000)))
            sent_chunks = _read_progress(path, obj, total_chunks, allow_complete=True)
            try:
                marker_data = read_json(marker)
            except Exception:
                marker_data = None  # 兼容旧版只写时间戳的标记
            if isinstance(marker_data, dict) and marker_data.get("total_chunks") == total_chunks:
                marker_chunks = marker_data.get("sent_chunks")
                if marker_chunks is not None:
                    if type(marker_chunks) is not int or not 0 <= marker_chunks <= total_chunks:
                        raise ValueError("uncertain 标记中的已确认进度无效")
                    sent_chunks = max(sent_chunks, marker_chunks)
            if sent_chunks == total_chunks:
                sent_chunks = total_chunks - 1
                progress_adjusted = True
            if sent_chunks != _read_progress(path, obj, total_chunks, allow_complete=True):
                if not _write_progress(path, obj, sent_chunks):
                    raise ValueError("无法保存重发进度；uncertain 标记仍保留")
                progress_adjusted = True
        except (OSError, ValueError, TypeError) as e:
            print(json.dumps({"ok": False, "error": "invalid_progress",
                              "file": name, "detail": str(e)}, ensure_ascii=False))
            return 2
        os.remove(marker)
    print(json.dumps({"ok": True, "resend": name, "uncertain_cleared": cleared,
                      "progress_adjusted": progress_adjusted}, ensure_ascii=False))
    return 0


def handle_message(session, msg):
    if msg.get("group_id"):
        return
    if msg.get("message_type") != 1:
        return
    from_user = msg.get("from_user_id") or ""
    if from_user != session.get("ilink_user_id"):
        log(f"忽略非本人消息（from={from_user[:6]}…）")
        return
    text = ""
    for item in msg.get("item_list") or []:
        if item.get("type") == 1:
            text = (item.get("text_item") or {}).get("text", "")
        elif item.get("type") == 3:
            text = (item.get("voice_item") or {}).get("text", "") or text
    if not text:
        log("收到一条无文本消息（图片/文件/无转写语音），v1 先跳过")
        return
    context = {
        "context_token": msg.get("context_token"),
        "from_user_id": from_user,
        "message_id": msg.get("message_id"),
        "at": int(time.time()),
    }
    atomic_write_json(LAST_CONTEXT_FILE, context)
    record = dict(context)
    record["text"] = text
    record["create_time_ms"] = msg.get("create_time_ms")
    record["received_at"] = int(time.time())
    fname = f"{uuid.uuid4().hex}.json"  # 内部生成文件名，不用上游 message_id 当路径
    dest = os.path.join(INBOX, fname)
    if not os.path.abspath(dest).startswith(os.path.abspath(INBOX) + os.sep):
        log(f"inbox 文件名越界，丢弃该条：{fname}")
        return
    atomic_write_json(dest, record)
    log(f"inbox 新消息：{fname}（{len(text)} 字）")


def cmd_serve(_args):
    session = load_session()
    if not session:
        print("尚未登录，请先 login + wait-login")
        return 2
    if os.path.exists(NEEDS_RELOGIN_FILE):
        print("存在 NEEDS_RELOGIN 标记，请重新扫码登录后再启动 serve")
        return 4
    atomic_write(PID_FILE, str(os.getpid()))
    base = (session.get("baseurl") or DEFAULT_BASE).rstrip("/")
    cursor = ""
    if os.path.exists(SYNC_BUF_FILE):
        with open(SYNC_BUF_FILE, encoding="utf-8") as f:
            cursor = f.read().strip()
    log(f"serve 启动，bot={session.get('ilink_bot_id')}")
    failures = 0
    stale_hits = 0
    stale_since = None
    serve_state = {
        "started_at": int(time.time()),
        "last_poll_ok_at": None,
        "last_poll_error": None,
        "last_poll_error_at": None,
        "last_send_ok_at": None,
        "last_send_error": None,
        "last_send_error_at": None,
        "stale_hits": 0,
        "stale_since": None,
    }

    def save_state():
        serve_state["stale_hits"] = stale_hits
        serve_state["stale_since"] = stale_since
        atomic_write_json(SERVE_STATE_FILE, serve_state)

    # 启动时立即写一份：serve_state.json 跨重启保留旧值，status 的“serve 启动”
    # 在第一次轮询完成前会显示上一次的旧时间；先写本次的，之后每轮再更新。
    save_state()

    try:
        while True:
            if not flush_outbox(session, serve_state):
                save_state()
                return 5
            body = {"get_updates_buf": cursor, "base_info": base_info()}
            try:
                status, payload = http_json(
                    "POST", base + "/ilink/bot/getupdates",
                    authed_headers(session["bot_token"]), body=body, timeout=45)
            except Exception as e:
                failures += 1
                serve_state["last_poll_error"] = type(e).__name__
                serve_state["last_poll_error_at"] = int(time.time())
                save_state()
                wait = 2 if failures < 3 else 30
                log(f"getupdates 异常：{type(e).__name__}，{wait}s 后重试")
                time.sleep(wait)
                continue
            code = errcode_of(payload)
            if code == SESSION_EXPIRED:
                # -14 可能是退避窗口内的暂时状态：先等、再重试，连续多次才认定真过期。
                if stale_hits == 0:
                    stale_since = int(time.time())
                stale_hits += 1
                action, wait = stale_next_action(stale_hits)
                if action == "retry":
                    atomic_write_json(STALE_FILE,
                                      {"since": stale_since, "hits": stale_hits})
                    log(f"bot_token 疑似暂时失效（-14，第 {stale_hits}/{TOKEN_STALE_MAX_HITS} 次），"
                        f"{wait}s 后重试；连续 {TOKEN_STALE_MAX_HITS} 次仍失败才认定过期重扫")
                    save_state()
                    time.sleep(wait)
                    continue
                mark_needs_relogin(f"getupdates -14 连续 {stale_hits} 次")
                save_state()
                return 5
            if status != 200 or code != 0:
                failures += 1
                serve_state["last_poll_error"] = f"http={status} code={code}"
                serve_state["last_poll_error_at"] = int(time.time())
                save_state()
                wait = 2 if failures < 3 else 30
                log(f"getupdates 失败 http={status} code={code}，{wait}s 后重试")
                time.sleep(wait)
                continue
            failures = 0
            if stale_hits:
                log(f"bot_token 已恢复（-14 自愈，共 {stale_hits} 次），继续服务")
                stale_hits = 0
                stale_since = None
                if os.path.exists(STALE_FILE):
                    os.remove(STALE_FILE)
            serve_state["last_poll_ok_at"] = int(time.time())
            serve_state["last_poll_error"] = None
            save_state()
            new_cursor = payload.get("get_updates_buf")
            if new_cursor is not None and new_cursor != cursor:
                cursor = new_cursor
                atomic_write(SYNC_BUF_FILE, cursor)
            for msg in payload.get("msgs") or []:
                handle_message(session, msg)
    except KeyboardInterrupt:
        log("serve 收到中断，退出")
        return 0
    finally:
        save_state()
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)


# ---------------------------------------------------------------- status

def _ago(ts):
    if not ts:
        return "—"
    delta = int(time.time()) - int(ts)
    if delta < 60:
        return f"{delta} 秒前"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    return f"{delta // 86400} 天前"


def _fmt_ts(ts):
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))


def cmd_status(_args):
    session = load_session()
    def count(d):
        if not os.path.isdir(d):
            return 0
        return len([n for n in os.listdir(d)
                    if os.path.isfile(os.path.join(d, n))
                    and not n.endswith(".progress.json")
                    and not n.endswith(".uncertain")])
    pid_alive = False
    if os.path.exists(PID_FILE):
        try:
            pid = int(open(PID_FILE).read().strip())
            os.kill(pid, 0)
            pid_alive = True
        except Exception:
            pid_alive = False
    print(f"登录状态：{'已登录' if session else '未登录'}")
    if session:
        print(f"  bot：{session.get('ilink_bot_id')}")
        print(f"  本人：{session.get('ilink_user_id')}")
        print(f"  网关：{session.get('baseurl')}")
        print(f"  登录时间：{_fmt_ts(session.get('saved_at'))}（{_ago(session.get('saved_at'))}）")
    print(f"待重新扫码：{'是（NEEDS_RELOGIN）' if os.path.exists(NEEDS_RELOGIN_FILE) else '否'}")
    print(f"serve 运行中：{'是' if pid_alive else '否'}")
    print(f"inbox 待处理：{count(INBOX)} 条；outbox 待发：{count(OUT_PENDING)} 条；已发：{count(OUT_SENT)} 条；死信：{count(OUT_DEAD)} 条")
    # 健康自检：最近一次轮询/发送的成功与失败、token 暂时失效状态、审计行数。
    state = {}
    if os.path.exists(SERVE_STATE_FILE):
        try:
            state = read_json(SERVE_STATE_FILE)
        except Exception:
            state = {}
    stale = {}
    if os.path.exists(STALE_FILE):
        try:
            stale = read_json(STALE_FILE)
        except Exception:
            stale = {}
    print("健康自检：")
    print(f"  serve 启动：{_fmt_ts(state.get('started_at'))}（{_ago(state.get('started_at'))}）")
    print(f"  token 状态：{'疑似暂时失效（-14 第 ' + str(stale.get('hits', state.get('stale_hits', 0))) + ' 次，自 ' + _fmt_ts(stale.get('since', state.get('stale_since'))) + '）' if stale or state.get('stale_hits') else '正常'}")
    print(f"  最近轮询成功：{_fmt_ts(state.get('last_poll_ok_at'))}（{_ago(state.get('last_poll_ok_at'))}）")
    print(f"  最近轮询失败：{state.get('last_poll_error') or '无'}"
          + (f"（{_fmt_ts(state.get('last_poll_error_at'))}）" if state.get('last_poll_error') else ""))
    print(f"  最近发送成功：{_fmt_ts(state.get('last_send_ok_at'))}（{_ago(state.get('last_send_ok_at'))}）")
    print(f"  最近发送失败：{state.get('last_send_error') or '无'}"
          + (f"（{_fmt_ts(state.get('last_send_error_at'))}）" if state.get('last_send_error') else ""))
    audit_lines = 0
    if os.path.exists(AUDIT_FILE):
        try:
            with open(AUDIT_FILE, encoding="utf-8") as f:
                audit_lines = sum(1 for _ in f)
        except Exception:
            audit_lines = -1
    print(f"  发送审计：{audit_lines} 条（state/send_audit.jsonl）" if audit_lines >= 0 else "  发送审计：读取失败")
    return 0


def _keep_type(value):
    iv = int(value)
    if iv < 1:
        raise argparse.ArgumentTypeError("--keep 必须 >= 1")
    return iv


def main():
    parser = argparse.ArgumentParser(description="微信 iLink 桥接")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    wl = sub.add_parser("wait-login")
    wl.add_argument("--timeout", type=int, default=300)
    sub.add_parser("serve")
    bk = sub.add_parser("backup")
    bk.add_argument("--keep", type=_keep_type, default=BACKUP_KEEP)
    sd = sub.add_parser("send")
    sd.add_argument("--text", required=True)
    rs = sub.add_parser("resend")
    rs.add_argument("file", help="outbox/pending 里的待发文件名（裸文件名）")
    si = sub.add_parser("send-image")
    si.add_argument("--file", required=True)
    sub.add_parser("status")
    args = parser.parse_args()
    ensure_dirs()
    return {
        "login": cmd_login,
        "wait-login": cmd_wait_login,
        "serve": cmd_serve,
        "backup": cmd_backup,
        "send": cmd_send,
        "resend": cmd_resend,
        "send-image": cmd_send_image,
        "status": cmd_status,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
