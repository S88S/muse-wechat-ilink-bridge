# 微信 iLink 桥接：让 Muse 在微信里回消息

一个 800 行左右的 Python 脚本，把 Muse 接进微信：微信里发消息，Muse 回复；Muse
想主动说句话，也能推到微信上。走微信官方 iLink / ClawBot 的 Bot 通道，
只用 Python 标准库，零第三方依赖。

这不是上游项目的 fork。桥是按自己的规格单写的实现，之后对照上游
[gfydfhcf/wechat-ilink-muse-bridge](https://github.com/gfydfhcf/wechat-ilink-muse-bridge)
（MIT）做了两轮加固，补上了它踩过的坑，做法见下文。

## 它怎么工作

- `login` / `wait-login`：扫码登录，会话只存本地 `state/session.json`（0600），
  不进代码、不打日志。
- `serve`：常驻长轮询。`getupdates` 收到消息写进 `inbox/`，`outbox/pending/`
  里的回复经 `sendmessage` 发出；发完的进 `outbox/sent/`。
- `send --text`：用缓存的 `context_token` 主动发一条消息。
- `status`：登录状态、serve 运行状态、轮询与发送最近的成功与失败、死信数。
- `backup`：留一份带时间戳的版本备份（`bridge.py.bak.YYYYMMDD_HHMM`），只留最近 5 份。

```
python3 bridge.py login        # 出二维码，扫码
python3 bridge.py wait-login   # 确认后保存会话
python3 bridge.py serve        # 常驻运行
python3 bridge.py status       # 健康自检
python3 bridge.py send --text "你好"   # 主动发一条
```

## 对照上游补的两轮加固

上游 skill 的一次真实部署踩过的坑，和我们自己的实测，都进了这两轮。

**第一轮：发送别再“假装成功”**

1. **errcode -14 先等再重试**：token 失效可能是退避窗口内的暂时状态。
   60 秒等一轮，连续 5 次仍失败才认定真过期、写 `NEEDS_RELOGIN` 叫人重扫。
   中途恢复自动自愈，不打扰人。
2. **服务端拒绝的发送进死信**：`outbox/dead/`，不再下轮盲重试。
   服务端偶尔收了消息却不回回执，重发等于对方收到两条。传输层异常
   （断网、超时）才留 pending 重试。
3. **正文守卫**：空正文、或以 `--` 开头的正文直接拒发。
   上游出过事故：worker 漏了占位符，把 `--key` 当消息发出去了。
4. **发送审计 + 健康自检**：每次发送结果写 `state/send_audit.jsonl`，
   `status` 能看到轮询和发送最近的成功与失败。排障不用猜。
5. **修了一个旧 bug**：以前只看 HTTP 状态码，服务端回 200 但正文
   errcode 是 -14，也会被当成发送成功。现在成功必须是 200 且 errcode 为 0。

**第二轮：备份回滚成规矩，上游跟进有办法**

1. 部署前自动留带时间戳的备份，只留最近 5 份；回滚一分钟能恢复到上一版，
   动手前先把当前版另存，永不销毁。
2. 上游 Release 跟进办法写成文档（`docs/UPSTREAM_FOLLOWUP.md`）：每月查一次
   Release，只跟值得跟的改动；跟进只跟“主意”，不克隆代码、不自动升级。
3. 连发合并、typing 提示、引用缓存三项评估完**都不做**，各有明确理由：
   合并会混掉不同回复的对应关系；typing 没有确认过的接口，加上轮询延迟
   反而像坏了；引用字段没确认，猜错会把正常发送搞进死信。

## 实测发现的一个新码：errcode -2

部署验证时遇到过上游文档里没有的码：用 11 月 27 日的旧 `context_token`
发消息，服务端回 `http=200, errcode=-2`。处理是按过期走：留 pending、
不进死信，等人在微信里随便发一句刷新 token 后自动补发。已证实：
刷新后补发成功，`-2 = context_token 过期`。

## 刻意没做的事

- 入站图片/文件接收、daemon 模式、Docker、多账号：用不上，不做。
- Bot 不能先开口：微信侧必须先发一句，`context_token` 才刷新，
  主动推送才能发出去。这是 iLink 免费版的规矩，不是 bug。

## 测试

`tests/` 里 69 项检查，假会话 + 桩 HTTP，不联网，一键全跑：

```
python3 tests/run_all.py
```

覆盖正文校验、死信、-14 / -2 留 pending、传输异常重试、备份命名与清理，
并检查测试辅助器能从项目副本定位桥接程序；部署专用回滚脚本不纳入公开包或测试。

## 致谢

思路对照了上游 `gfydfhcf/wechat-ilink-muse-bridge` 及其 skill 仓库
`samirlindskog538-web/muse-wechat-ilink-skill` 的部署经验。感谢他们的
公开记录——尤其是“-14 不一定是真过期”和“发送失败绝不手动重试”这两条。

## License

MIT，见 [LICENSE](LICENSE)。
