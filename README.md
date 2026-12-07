# 微信 iLink → Muse 桥接

这是一个独立的 Python 桥接程序，将微信 iLink / ClawBot Bot 通道接入 Muse：你在微信里发消息，Muse 可以处理并回复；满足微信侧条件时，Muse 也可以主动向微信发送消息。程序使用 Python 标准库，不需要安装第三方 Python 包。

本项目是独立实现，不是上游项目的 fork，也不代表微信或 Muse 的开发、运营主体。开发过程中参考了上游公开的部署经验；具体行为以本仓库代码和测试为准。相关改进记录见下文和 [`docs/UPSTREAM_FOLLOWUP.md`](docs/UPSTREAM_FOLLOWUP.md)。

## 功能概览

- `login` / `wait-login`：扫码登录，会话保存在本地 `state/session.json`，文件权限为 `0600`；不会写入代码或日志。
- `serve`：常驻长轮询。`getupdates` 收到的消息写入 `inbox/`；`outbox/pending/` 中待发的回复通过 `sendmessage` 发送，发送完成后归档到 `outbox/sent/`。
- `send --text`：使用缓存的 `context_token` 主动发送消息。
- `status`：查看登录和服务状态、最近的轮询与发送结果，以及死信数量。
- `backup`：创建带时间戳的版本备份（`bridge.py.bak.YYYYMMDD_HHMM`），只保留最近 5 份。

## 快速开始

需要 Python 3。克隆或下载仓库后，在项目根目录运行：

```sh
python3 bridge.py login        # 显示二维码，用微信扫码
python3 bridge.py wait-login   # 确认登录并保存会话
python3 bridge.py serve        # 启动常驻服务
python3 bridge.py status       # 查看健康状态
python3 bridge.py send --text "你好"   # 主动发送一条消息
```

请按自己的 Muse 部署方式配置消息收取与回复流程；上面的命令展示桥接程序本身的入口，不会替你配置或启动 Muse。

## 本地数据与安全

登录会话、收发消息和运行状态会保存在本地。`state/`、`inbox/` 和 `outbox/` 已列入 `.gitignore`，但忽略规则不是安全边界：提交前仍要检查暂存区和 `git diff`，不要上传会话文件、二维码、令牌、真实聊天内容、日志或机器专属配置。备份和日志也应按可能包含敏感信息的文件妥善保管。

发现疑似安全漏洞时，请使用 [`SECURITY.md`](SECURITY.md) 中的私密报告方式，不要在公开 Issue 中披露细节。

## 稳定性改进

本项目参考上游公开的部署经验，并结合本项目的实际测试做了两轮加固。

**第一轮：让发送结果可信**

1. **errcode -14 先等待再重试**：token 失效可能只是退避窗口内的暂时状态。每轮等待 60 秒，连续 5 次仍失败才判定需要重新登录并写入 `NEEDS_RELOGIN`；若中途恢复则自动继续。
2. **服务端拒绝的发送进入死信**：消息放入 `outbox/dead/`，不再盲目重试；因为服务端可能收到了消息却未返回回执，重发可能造成重复。断网、超时等传输层异常则保留 pending 并重试。
3. **正文校验**：空正文或以 `--` 开头的正文会被拒发，避免误把命令占位符当消息发送。
4. **发送审计与健康检查**：发送结果写入 `state/send_audit.jsonl`，`status` 会显示最近的轮询和发送成功/失败情况。
5. **校验服务端响应正文**：只有 HTTP 状态码为 200 且响应 `errcode` 为 0 才算发送成功；避免把 HTTP 200 但业务错误码为 -14 误判为成功。

**第二轮：备份与上游跟进**

1. 部署前创建带时间戳的备份，只保留最近 5 份；更新前保留当前版本，便于回滚。
2. 上游 Release 跟进流程记录在 [`docs/UPSTREAM_FOLLOWUP.md`](docs/UPSTREAM_FOLLOWUP.md)：定期查看 Release，只评估值得借鉴的改动，不克隆代码、不自动升级。
3. 评估后暂不实现连发合并、typing 提示和引用缓存：合并可能混淆不同回复的对应关系；typing 接口尚未确认且轮询延迟可能造成误解；引用字段未经确认，猜测可能导致正常发送失败。

## 已验证的额外错误码

部署验证中遇到过上游文档未说明的错误码 `-2`：使用较旧的 `context_token` 发送时，服务端返回 `http=200, errcode=-2`。程序将它按 token 过期处理：消息留在 pending，不进入死信；用户在微信里发消息刷新 token 后，程序可自动补发。该行为已通过实际部署验证。

## 当前范围

- 暂不支持入站图片/文件接收、daemon 模式、Docker 或多账号。
- Bot 无法在微信侧尚未发过消息时先行开口：需先由微信侧发一条消息刷新 `context_token`，之后才能主动推送。这是当前 iLink 通道的限制，不是桥接程序故障。

## 测试

`tests/` 包含 69 项检查，使用假会话和桩 HTTP，不联网。运行完整测试：

```sh
python3 tests/run_all.py
```

测试覆盖正文校验、死信、-14 / -2 留 pending、传输异常重试、备份命名与清理，以及测试辅助器从项目副本定位桥接程序的行为。部署专用回滚脚本不在公开包或测试范围内。

## 参与贡献与安全报告

欢迎提交问题和改进。请先阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)，了解 Issue、PR、测试、隐私和代码来源规则。安全漏洞请使用 [`SECURITY.md`](SECURITY.md) 中的私密报告入口，不要公开发布细节。

## 致谢

感谢上游 [`gfydfhcf/wechat-ilink-muse-bridge`](https://github.com/gfydfhcf/wechat-ilink-muse-bridge) 及其 skill 仓库 [`samirlindskog538-web/muse-wechat-ilink-skill`](https://github.com/samirlindskog538-web/muse-wechat-ilink-skill) 分享的部署经验，尤其是“-14 不一定是真过期”和“发送失败不要手动盲目重试”这两点。

## 许可证

本项目继续采用现有的 [MIT 许可证](LICENSE)。它允许使用、修改和再分发软件（包括商业使用），但再分发时须保留版权与许可证声明；软件按“现状”提供，不附带明示或默示担保。第三方名称和素材仍受其各自权利与许可证约束。贡献规则见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。
