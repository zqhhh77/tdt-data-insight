# 来源与适配

本工作流为原创，历史宿主方案已迁移到 AgentScope 2.x，无需旧 CLI、Node Sidecar 或跨语言桥接。

- AgentScope 固定 **2.0.12**，PyPI 安装、uv.lock 锁定，许可 Apache-2.0。来源 https://github.com/agentscope-ai/agentscope ，实际 API 以安装版本为准。
- 使用 Agent、ReActConfig、ModelConfig、FunctionTool、Toolkit、OpenAIChatModel、OpenAICredential、ContextConfig。宿主注入 SKILL.md 和工具定义，references 供维护者查阅。
- Wren/Vanna 仅为方法参考。没有真实 Wren MCP 端点、版本/schema，未接入也未复制代码；目前直接读取授权 MySQL information_schema 和管理员 context，不声称外部工具可用。
- 浏览器使用本地 amis 6.13.0 SDK 渲染结构化报表。发布来源为 npm 的 amis 包，许可证位于 web/vendor/amis-6.13.0/LICENSE。

上线前审查锁定依赖许可、模型数据边界和账号权限；验证范围见 docs/acceptance.md。
