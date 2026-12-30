# NoPass Agent Plugins

[NoPass Agent](https://github.com/jshdcn/nopass-agent) 的扩展仓库。每个扩展按 [Agent Plugins 1.1](https://agent-plugins.org/) 格式打包，统一提供 `plugin.json`、`skills/`、`mcp.json` 等标准组件，可被 NoPass Agent 及其他兼容客户端加载。

## 插件列表

| 插件名 | 名称 | 版本 | 说明 |
| --- | --- | --- | --- |
| `anti-cheating-assistant` | 风控助手 | 1.1.0 | 业务安全、风控与反作弊助手，支持业务梳理、三流图建模、风险分析、问题定位、方案设计与黑话查询。详见 [插件说明](plugins/anti-cheating-assistant/README.md) |

## 目录结构

```
nopass-agent-plugins/
├── plugins/
│   └── anti-cheating-assistant/     # 单个插件源码
│       ├── plugin-meta.json         # 插件元数据（name、version、mcpServers 等）
│       ├── SKILL.md                 # Agent Skill 主文件（frontmatter name 与插件名一致）
│       ├── references/              # 参考资料
│       ├── scripts/                 # 技能脚本
│       ├── assets/icon.png          # 插件图标（512×512）
│       └── README.md                # 插件说明
├── packaging/
│   └── build_plugins.py             # 从插件源码构建全部产物
├── LICENSE
└── .github/workflows/
    ├── build-plugins.yml            # PR 构建校验；tag 发布
    └── refresh-slang-dict.yml       # 定时同步黑话词典
```

## 新增插件

1. 在 `plugins/` 下新建目录，目录名即插件名，需符合 Agent Plugins 的 name 规则（小写字母、数字、`-`、`.`）。
2. 编写 `plugin-meta.json`（必填：`name`、`displayName`、`version`、`description`、`author`、`homepage`、`repository`、`license`、`keywords`；可选：`mcpServers`、`privacyPolicyUrl`）。
3. 编写 `SKILL.md`（frontmatter 的 `name` 必须等于插件名），按需放置 `references/`、`scripts/`、`assets/icon.png`。
4. 本地执行 `python3 packaging/build_plugins.py --check` 校验产物。
5. 提 PR 合并后，打 tag `<插件名>-v<版本>`（例如 `anti-cheating-assistant-v1.1.0`），CI 会创建 Release 并刷新分发分支。

## 构建与产物

`python3 packaging/build_plugins.py` 从 `plugins/` 单一源生成：

- `dist/agent-plugins/<插件名>/`：Agent Plugins 1.1 插件目录（`plugin.json`、`mcp.json`、`skills/<插件名>/`、`assets/icon.png`、`LICENSE`）
- `dist/claude-marketplace/`：Claude Code 插件市场目录（含全部插件）
- `dist/<插件名>-agent-plugins-<版本>.zip`：各插件的 Agent Plugins 压缩包
- `dist/nopass-agent-plugins-claude-marketplace.zip`：Claude Code 市场压缩包

打 `<插件名>-v<版本>` tag 时，CI 校验 tag 与 `plugin-meta.json` 的 `version` 一致，上传该插件的 Agent Plugins 压缩包和市场压缩包，并更新两个分发分支：

- `dist-agent-plugins`：按插件名分目录，各目录即一个插件包内容
- `dist-claude-marketplace`：Claude Code 市场目录

## 安装

### Agent Plugins 客户端

从 Releases 下载 `<插件名>-agent-plugins-<版本>.zip`，解压得到插件根目录（`plugin.json`、`mcp.json`、`skills/`、`assets/`），按客户端入口从本地目录安装；`dist-agent-plugins` 分支的 `<插件名>/` 目录是同一份内容。

### NoPass Agent

由 NoPass Agent 仓库的 `packaging/plugins.json` 锁定本仓库 Release 资产并构建插件 deb，详见 NoPass Agent 文档。

### Claude Code

```bash
/plugin marketplace add jshdcn/nopass-agent-plugins@dist-claude-marketplace
/plugin install anti-cheating-assistant@jshdcn-plugins
```

## 开源协议

[MIT](LICENSE)
