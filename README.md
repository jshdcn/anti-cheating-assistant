# 风控助手(Anti Cheating Assistant)

一个专注于业务安全、风控、反作弊领域的AI插件，同时也是一个标准的Agent Skill。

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
anti-cheating-assistant/
├── plugin.json                          # Agent Plugins 1.0插件清单
├── mcp.json                             # RAG检索MCP（streamable-http）
├── assets/
│   └── icon.png                         # 插件图标（512×512）
├── LICENSE                              # 开源协议
├── README.md                            # 本文件
└── skills/
    └── anti-cheating-assistant/
        ├── SKILL.md                     # 技能主文件
        ├── references/                  # 参考资料目录
        │   ├── underground-slang-lexicon.md   # 黑话词典
        │   ├── underground-slang-index.md     # 黑话词典索引
        │   ├── book-index.md                  # 反作弊论索引
        │   ├── methodology-core-theories.md   # 反作弊核心理论
        │   ├── on-anti-cheating.md            # 反作弊论
        │   ├── playbook-account-security.md   # 账号安全手册
        │   ├── playbook-content-security.md   # 内容安全手册
        │   ├── playbook-financial-security.md # 资金安全手册
        │   ├── playbook-marketing-security.md # 营销安全手册
        │   ├── playbook-mobile-security.md    # 移动安全手册
        │   ├── playbook-transaction-security.md # 交易安全手册
        │   ├── risk-problems-table.md         # 风险问题一览表
        │   └── solution-list.md               # 参考解决方案MCP
        └── scripts/                     # 脚本目录
            ├── pull_slang_dict.py       # 拉取合并后的黑话词典
            └── three_flow_graph_analysis.py # 三流图分析工作流
```

## 安装

### 插件方式（Agent Plugins 1.0）

- GitHub Copilot CLI：`copilot plugin install jshdcn/anti-cheating-assistant`
- VS Code（Copilot）：命令面板执行`Chat: Install Plugin from Source`，填仓库地址
- 其他支持Agent Plugins的客户端，按其插件入口从仓库或本地目录安装

安装插件后会同时接入`rag` MCP服务：`https://mcp.hdconsultatio.com/mcp`（streamable-http，MCP 2026-07-28）。

### Skill方式

```bash
npx skills add jshdcn/anti-cheating-assistant
```

## 使用限制

- 仅围绕业务安全、风控、反作弊领域提供建议
- 每次只触发一种技能
- 一次只追问一个问题

## 开源协议

[MIT](LICENSE)