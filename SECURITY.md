# 安全报告

如果你发现可能影响本项目或其使用者的安全漏洞，请通过 GitHub 的私密漏洞报告联系维护者。打开本仓库的 [Security → Advisories 页面](https://github.com/S88S/muse-wechat-ilink-bridge/security/advisories)，选择 **Report a vulnerability**（报告漏洞）并填写私密表单。该功能已在本仓库启用。

**请不要**把漏洞细节、可利用步骤或凭证发布到公开 Issue、Pull Request、讨论区或社交媒体。私密报告流程说明见 [GitHub 官方文档](https://docs.github.com/code-security/security-advisories/guidance-on-reporting-and-writing/privately-reporting-a-security-vulnerability)。

## 报告中请提供

- 受影响的提交、文件或行为；
- 问题的影响范围和必要前提；
- 可重复的复现步骤，以及尽可能精简的概念验证；
- 已知的缓解措施或修复建议（如有）。

请在报告中使用虚构示例或已脱敏材料。不要附上真实会话文件、访问令牌、二维码、用户聊天记录、个人信息或可登录的账号资料。

## 安全测试边界

请仅在自己控制的本地副本、假会话和测试桩上验证问题。不要尝试访问他人账号或数据、向真实用户发送测试消息、干扰微信或其他第三方服务，也不要收集与验证漏洞无关的数据。

如果凭证或会话材料已经暴露，请按已泄露处理并尽快撤销或轮换；仅从代码中删除不代表凭证已安全。

## 维护范围与披露

目前请以 `main` 分支上的最新代码为维护范围；如后续发布正式版本，会在此更新支持范围。维护者会评估报告并通过 GitHub 私密报告沟通后续处理；目前没有固定的响应或修复时限承诺。请在与维护者协调披露时间前，不公开尚未修复的问题细节。
