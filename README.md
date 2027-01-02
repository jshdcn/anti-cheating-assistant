# NoPass Agent Plugins

[NoPass Agent](https://github.com/jshdcn/nopass-agent) 的扩展仓库。每个扩展按 [Agent Plugins 1.1](https://agent-plugins.org/) 格式打包，统一提供 `plugin.json`、`skills/`、`mcp.json` 等标准组件，可被 NoPass Agent 及其他兼容客户端加载。

## 插件列表

| 插件名 | 名称 | 版本 | 说明 |
| --- | --- | --- | --- |
| `anti-cheating-assistant` | 风控助手 | 1.1.0 | 业务安全、风控与反作弊助手，支持业务梳理、三流图建模、风险分析、问题定位、方案设计与黑话查询。详见 [插件说明](plugins/anti-cheating-assistant/README.md) |
| `mcp-server-fetch` | Fetch MCP Server | 2027.1.2 | stdlib MCP stdio网页抓取与Markdown提取，调用系统`curl`，默认拒绝私有/回环/链路本地地址。详见 [插件说明](plugins/mcp-server-fetch/README.md) |
| `mcp-server-git` | Git MCP Server | 2027.1.2 | stdlib MCP stdio Git仓库读取、检索与变更操作，调用系统`git`，不依赖GitPython。详见 [插件说明](plugins/mcp-server-git/README.md) |

## 目录结构

```
nopass-agent-plugins/
├── plugins/
│   └── anti-cheating-assistant/     # 单个插件源码
│       ├── plugin-meta.json         # 插件元数据（name、version、mcpServers 等）
│       ├── assets.lock.json         # 随包注入的外部产物锁（可选）
│       ├── SKILL.md                 # Agent Skill 主文件（frontmatter name 与插件名一致）
│       ├── references/              # 参考资料（不含上游维护的词典正文）
│       ├── scripts/                 # 技能脚本
│       ├── bin/                     # stdio插件启动脚本（可选）
│       ├── lib/                     # stdio插件源码（可选，随包复制）
│       ├── NOTICE                   # 上游来源与许可证说明（可选）
│       ├── assets/icon.png          # 插件图标（512×512）
│       └── README.md                # 插件说明
├── packaging/
│   └── build_plugins.py             # 从插件源码构建全部产物
├── LICENSE
└── .github/workflows/
    └── build-plugins.yml            # PR 构建校验；tag 发布
```

## 新增插件

1. 在 `plugins/` 下新建目录，目录名即插件名，需符合 Agent Plugins 的 name 规则（小写字母、数字、`-`、`.`）。
2. 编写 `plugin-meta.json`（必填：`name`、`displayName`、`version`、`description`、`author`、`homepage`、`repository`、`license`、`keywords`；可选：`mcpServers`、`privacyPolicyUrl`）。
3. 编写 `SKILL.md`（frontmatter 的 `name` 必须等于插件名），按需放置 `references/`、`scripts/`、`assets/icon.png`。
4. 若技能依赖别处维护的大体积产物，只写 `assets.lock.json` 锁上游，不把正文存进本仓库（见下节）。
5. stdio MCP插件优先使用宿主机系统命令与系统Python标准库；需要第三方Python包时按Debian/Ubuntu包版本声明并依赖宿主机安装，不再向插件打包wheel或`site-packages/`。
6. 本地执行 `python3 packaging/build_plugins.py --check` 校验产物。
7. 提 PR 合并后，打 tag `<插件名>-v<版本>`（例如 `anti-cheating-assistant-v1.1.0`），CI 会创建 Release 并刷新分发分支。

## 外部产物锁

插件目录下的 `assets.lock.json` 记录随包注入的上游产物：仓库、目录、commit 与逐文件 `sha256`。构建时按 commit 从 `raw.githubusercontent.com` 下载、校验后注入 `skills/<插件名>/<dest>/`，缓存落在 `.cache/assets/`；仓库只留锁文件，不留产物正文。

```json
{
  "resources": [
    {
      "name": "slang-lexicon",
      "repo": "jshdcn/underground-slang-lexicon",
      "path": "skill",
      "commit": "<上游提交>",
      "dest": "references",
      "stats": { "file": "underground-slang-lexicon.md", "countPattern": "词条合计：\\*\\*(\\d+)\\*\\*" },
      "files": { "underground-slang-lexicon.md": { "sha256": "<摘要>", "size": 0 } }
    }
  ]
}
```

规则：

- 产物按 commit 锁定，同一 tag 构建可复现；上游更新不会自动进入插件，必须显式更新锁文件并提 PR。
- `stats` 可选，用于按注入产物重写 SKILL.md 里 `N词条/约NKB` 形式的规模描述。
- `--offline` 只用 `.cache/assets/` 里的缓存构建，缺少缓存即失败。

## stdio Python运行时

本仓库不再维护`runtime.lock.json`，也不再运行`pip download`或向插件打包`site-packages/`。stdio MCP插件源码放在`plugins/<name>/lib/`，启动脚本使用宿主机`python3`直接加载；第三方能力优先走系统命令（如`curl`、`git`）或宿主机的Debian/Ubuntu系统包，不再从PyPI拉取wheel。`mcp-server-fetch`和`mcp-server-git`的协议层与业务逻辑均只用Python标准库，分别调用系统`curl`和`git`。

### 更新黑话词典

词典本体在 [jshdcn/underground-slang-lexicon](https://github.com/jshdcn/underground-slang-lexicon) 维护，本仓库只锁 commit：

```bash
python3 packaging/build_plugins.py --update-lock
git diff plugins/*/assets.lock.json
```

有变化就提 PR，审查后合并、按需升版本并打 tag。更新不再由定时机器人直推 `main`。

## 构建与产物

`python3 packaging/build_plugins.py` 从 `plugins/` 单一源生成：

- `dist/agent-plugins/<插件名>/`：Agent Plugins 1.1 插件目录（`plugin.json`、`mcp.json`、`skills/<插件名>/`、`assets/icon.png`、`bin/`、`lib/`、`NOTICE`、`LICENSE`）
- `dist/claude-marketplace/`：Claude Code 插件市场目录（含全部插件）
- `dist/<插件名>-agent-plugins-<版本>.zip`：各插件的 Agent Plugins 压缩包
- `dist/nopass-agent-plugins-claude-marketplace.zip`：Claude Code 市场压缩包
- `dist/nopass-marketplace/.nopass-plugin/marketplace.json`：本仓库自己的插件清单（与 `.claude-plugin` 同构），条目指向 Agent Plugins 包：`name`、`version`、`asset`、`bytes`、`sha256`

两份清单各管一边：`.claude-plugin/marketplace.json`描述 Claude 目录（`.claude-plugin/`、`.mcp.json`），给 Claude Code 用，保持原样；`.nopass-plugin/marketplace.json`描述 Agent Plugins 包（`plugin.json`、`mcp.json`），多带`version`、`asset`与`sha256`，**NoPass Agent 只认这一份**。

打 `<插件名>-v<版本>` tag 时，CI 校验 tag 与 `plugin-meta.json` 的 `version` 一致，上传该插件的 Agent Plugins 压缩包和市场压缩包，并更新两个分发分支、刷新滚动 Release`plugins-latest`（全部 zip + `nopass-marketplace.json`）：

- `dist-agent-plugins`：按插件名分目录，各目录即一个插件包内容
- `dist-claude-marketplace`：Claude Code 市场目录
- `plugins-latest`：永远对应当前 main 构建出的完整插件集合，下游按`nopass-marketplace.json`取插件、版本与zip摘要

## 安装

### Agent Plugins 客户端

从 Releases 下载 `<插件名>-agent-plugins-<版本>.zip`，解压得到插件根目录（`plugin.json`、`mcp.json`、`skills/`、`assets/`），按客户端入口从本地目录安装；`dist-agent-plugins` 分支的 `<插件名>/` 目录是同一份内容。

### NoPass Agent

NoPass Agent 仓库不写死插件版本：它的`packaging/plugins-source.json`只指到本仓库的`plugins-latest`，打包时读这里的`nopass-marketplace.json`决定打哪些插件、哪个版本，并按其中每条记录的`sha256`校验 zip，详见 NoPass Agent 文档。

### Claude Code

```bash
/plugin marketplace add jshdcn/nopass-agent-plugins@dist-claude-marketplace
/plugin install anti-cheating-assistant@jshdcn-plugins
```

## 开源协议

[MIT](LICENSE)
