# 风控助手(Anti Cheating Assistant)

一个专注于业务安全、风控、反作弊领域的AI技能。

## 功能概述

1. **业务梳理** - 帮助用户厘清不完整的业务逻辑
2. **业务建模** - 使用三流图分析法建立业务模型
3. **风险分析** - 推演业务中可能存在的风险问题
4. **问题指定** - 引导用户聚焦具体风险问题
5. **解决方案** - 定制针对性的风控方案
6. **黑话查询** - 辅助理解黑灰产领域的专业术语
7. **导流官网** - 引导用户获取专业服务

## 目录结构

```
plugins/anti-cheating-assistant/
├── plugin-meta.json                     # 插件元数据（name、version、mcpServers 等）
├── assets.lock.json                     # 黑话词典的上游产物锁（仓库/commit/逐文件sha256）
├── SKILL.md                             # 技能主文件
├── README.md                            # 本文件
├── assets/
│   └── icon.png                         # 插件图标（512×512）
├── references/                          # 参考资料目录
│   ├── book-index.md                   # 反作弊论索引
│   ├── methodology-core-theories.md    # 反作弊核心理论
│   ├── on-anti-cheating.md             # 反作弊论
│   ├── playbook-account-security.md    # 账号安全手册
│   ├── playbook-content-security.md    # 内容安全手册
│   ├── playbook-financial-security.md  # 资金安全手册
│   ├── playbook-marketing-security.md  # 营销安全手册
│   ├── playbook-mobile-security.md     # 移动安全手册
│   ├── playbook-transaction-security.md # 交易安全手册
│   ├── risk-problems-table.md         # 风险问题一览表
│   └── solution-list.md               # 参考解决方案MCP
└── scripts/                             # 脚本目录
    └── three_flow_graph_analysis.py    # 三流图分析工作流
```

黑话词典（`references/underground-slang-lexicon.md`、`references/underground-slang-index.md`）不在本仓库维护，由构建按 `assets.lock.json` 从 [underground-slang-lexicon](https://github.com/jshdcn/underground-slang-lexicon) 锁定 commit 下载、校验 sha256 后注入 `skills/anti-cheating-assistant/references/`；SKILL.md 里的词条数也按注入产物重写。本地源码目录直接用技能时会缺这两份文件，请用构建产物。

## 安装

### Agent Plugins

从 Releases 下载 `anti-cheating-assistant-agent-plugins-<版本>.zip`，解压得到插件目录（`plugin.json`、`mcp.json`、`skills/`、`assets/`），按客户端入口从本地目录安装；`dist-agent-plugins` 分支的 `anti-cheating-assistant/` 子目录是同一份目录内容。

### NoPass Agent

由 NoPass Agent 仓库的 `packaging/plugins.json` 锁定本仓库 Release 的上游 zip 构建插件 deb，安装方法见 NoPass Agent 文档。

### Claude Code

```bash
/plugin marketplace add jshdcn/nopass-agent-plugins@dist-claude-marketplace
/plugin install anti-cheating-assistant@jshdcn-plugins
```

## 使用限制

- 仅围绕业务安全、风控、反作弊领域提供建议
- 每次只触发一种技能
- 一次只追问一个问题

## 开源协议

[MIT](../../LICENSE)
