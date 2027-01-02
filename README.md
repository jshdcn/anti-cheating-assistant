# NoPass Agent Plugins

[NoPass Agent](https://github.com/jshdcn/nopass-agent) 的扩展仓库。每个扩展按 [Agent Plugins 1.1](https://agent-plugins.org/) 格式打包，统一提供 `plugin.json`、`skills/`、`mcp.json` 等标准组件，可被 NoPass Agent 及其他兼容客户端加载。

## 插件列表

| 插件名 | 名称 | 版本 | 说明 |
| --- | --- | --- | --- |
| `anti-cheating-assistant` | 风控助手 | 1.1.0 | 业务安全、风控与反作弊助手，支持业务梳理、三流图建模、风险分析、问题定位、方案设计与黑话查询。详见 [插件说明](plugins/anti-cheating-assistant/README.md) |
| `mcp-server-fetch` | Fetch MCP Server | 2026.12.25 | stdio MCP网页抓取与Markdown提取，默认拒绝私有/回环/链路本地地址。详见 [插件说明](plugins/mcp-server-fetch/README.md) |
| `mcp-server-git` | Git MCP Server | 2026.12.25 | stdio MCP Git仓库读取、检索与变更操作，宿主机需有`git`命令。详见 [插件说明](plugins/mcp-server-git/README.md) |

## 目录结构

```
nopass-agent-plugins/
├── plugins/
│   └── anti-cheating-assistant/     # 单个插件源码
│       ├── plugin-meta.json         # 插件元数据（name、version、mcpServers 等）
│       ├── assets.lock.json         # 随包注入的外部产物锁（可选）
│       ├── runtime.lock.<架构>-cp<py>.json # stdio插件分平台Python依赖wheel锁（可选）
│       ├── SKILL.md                 # Agent Skill 主文件（frontmatter name 与插件名一致）
│       ├── references/              # 参考资料（不含上游维护的词典正文）
│       ├── scripts/                 # 技能脚本
│       ├── bin/                     # stdio插件启动脚本（可选）
│       ├── assets/icon.png          # 插件图标（512×512）
│       └── README.md                # 插件说明
├── packaging/
│   ├── runtime_target.py            # 目标平台标识（如 x86_64-cp314 / aarch64-cp314）与锁文件命名
│   ├── lock_runtime.py              # 按目标平台解析并生成运行时锁文件
│   ├── vendor_runtime.py            # 按目标锁下载、校验并解包插件依赖到 site-packages/
│   ├── build_plugins.py             # 单目标分片构建（--target）与分片合并（--merge）
│   └── check_site_packages.py       # 在本机 Python 下逐个真实加载插件 .so 做自检
├── tests/
│   └── test_multiarch.py            # 锁选择、缺目标拒绝、合并校验等单元测试
├── LICENSE
└── .github/workflows/
    └── build-plugins.yml            # PR 构建校验；tag 发布
```

## 新增插件

1. 在 `plugins/` 下新建目录，目录名即插件名，需符合 Agent Plugins 的 name 规则（小写字母、数字、`-`、`.`）。
2. 编写 `plugin-meta.json`（必填：`name`、`displayName`、`version`、`description`、`author`、`homepage`、`repository`、`license`、`keywords`；可选：`mcpServers`、`privacyPolicyUrl`）。
3. 编写 `SKILL.md`（frontmatter 的 `name` 必须等于插件名），按需放置 `references/`、`scripts/`、`assets/icon.png`。
4. 若技能依赖别处维护的大体积产物，只写 `assets.lock.json` 锁上游，不把正文存进本仓库（见下节）。
5. stdio MCP插件若需要Python依赖，用 `lock_runtime.py` 为全部构建目标生成 `runtime.lock.<arch>-cp<py>.json`（见下节）；本地构建前先执行 `python3 packaging/vendor_runtime.py --arch <arch> --python <py>` 解包对应目标依赖。
6. 本地执行 `python3 packaging/build_plugins.py --target <arch>-cp<py> --check` 构建并校验单个目标分片；PR 的 CI 会在 x86_64 与 aarch64 原生跑手上分别构建并逐个 import 自检 `.so`。
7. 提 PR 合并后，打 tag `<插件名>-v<版本>`（例如 `anti-cheating-assistant-v1.1.0`），或在 Actions 手动运行 `build-plugins`（workflow_dispatch）刷新 `plugins-latest`。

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

## stdio Python依赖锁

含编译型 `.so` 的插件不能打通用 `all` 包跨架构复用：锁文件按目标平台拆分命名为 `plugins/<name>/runtime.lock.<arch>-cp<py>.json`（如 `runtime.lock.x86_64-cp314.json`）。**目标平台不在仓库里声明**，由构建主机实测决定：跑手的 `platform.machine()` 与系统 `python3` 版本就是目标，仓库里实际存在哪几份锁文件，就代表当前支持哪些目标。发行版升级导致 Python 大版本变化时，用新目标的锁文件**替换**旧的（不累积多代共存），并把构建机器同步到同一发行版。

- 生成或更新锁：执行 `python3 packaging/lock_runtime.py`（默认就是当前主机的实测目标；要补另一平台再显式 `--targets <arch>-cp<py>`，可加 `--plugin <目录名>` 限定插件）。跨平台生成依靠 `pip download --platform manylinux2014_<arch> --python-version <py> --abi cp<py> --abi abi3 --only-binary=:all:` 解析，不需要目标机器在场。
- 解包依赖：执行 `python3 packaging/vendor_runtime.py --arch <arch> --python <py>`，先清空旧的 `site-packages/` 与 `licenses/`，再按对应目标锁逐个校验 `sha256` 和 `size` 后解包。没有 `runtime.lock.*.json` 的插件视为纯 Python/通用插件（如 `anti-cheating-assistant`），不生成 `site-packages/`；**有锁但缺当前目标锁时直接报错中止，绝不产出空依赖包**。
- `site-packages/` 和 `licenses/` 被 `.gitignore` 排除，不进仓库正文；同一轮构建只解包一种目标，切换目标前必须重跑对应目标的 `vendor_runtime.py`（或交给 CI 分平台原生跑手各自执行）。

### 更新黑话词典

词典本体在 [jshdcn/underground-slang-lexicon](https://github.com/jshdcn/underground-slang-lexicon) 维护，本仓库只锁 commit：

```bash
python3 packaging/build_plugins.py --update-lock
git diff plugins/*/assets.lock.json
```

有变化就提 PR，审查后合并、按需升版本并打 tag。更新不再由定时机器人直推 `main`。

## 构建与产物

打包分两步：**先分平台构建分片，再合并出唯一总清单**。

1. 单目标分片：`python3 packaging/build_plugins.py --check`（省略 `--target` 即按当前主机实测目标；要构建别的目标才显式给 `--target <arch>-cp<py>`，可加 `--with-claude` 同时产出 Claude 市场目录与 zip）。每个目标在各自的 `dist/` 下生成：
   - `dist/agent-plugins/<插件名>/`：Agent Plugins 1.1 插件目录（含该目标的 `site-packages/` 与 `licenses/`）
   - `dist/packages/<插件名>-agent-plugins-<版本>-<arch>-cp<py>.zip`：带运行时锁插件的分平台包；通用插件（无运行时锁）仍叫 `<插件名>-agent-plugins-<版本>.zip`
   - `dist/fragment.json`：本分片清单（schema `nopass-plugin-build-fragment/1`），记录每个插件的版本、`(arch, python, abi)`、资产名、`bytes` 和 `sha256`
2. 合并：`python3 packaging/build_plugins.py --merge <分片目录1> [<分片目录2> ...] --out <输出目录>`。合并时强制校验：插件集合与各仓库 `plugin-meta.json` 版本一致；带运行时锁插件的产物 `(arch, python)` 集合与仓库里 `runtime.lock.*.json` 声明的目标**完全一致**（少一个架构就失败，不会拿另一架构或空包顶替）；通用插件恰好一个 `any` 产物；每个 zip 的 `sha256`/`bytes` 重算核对。通过后产出全部 zip 与 `nopass-marketplace.json`（schema `nopass-plugin-marketplace/2`）：
   - 每个插件含 `name`、`displayName`、`version`、`description` 和 `artifacts` 数组；每个 `artifacts[i]` 为 `{arch, python, abi, asset, bytes, sha256}`。通用插件的 `arch`/`python`/`abi` 均为 `"any"`。
   - `.claude-plugin/marketplace.json`（Claude Code 用）与 `nopass-marketplace.json`（NoPass Agent 用）各管一边，**NoPass Agent 只认 `nopass-marketplace.json`**。`/2` 与旧的 `/1` 不兼容，旧版宿主只认 `/1` 会明确报错中止，不会拿错包；宿主需配套支持 `/2` 后才会按本机架构与 Python 版本选包并写入正确的 deb `Architecture`。

CI（`build-plugins`）行为：
- PR 与 main 构建：`build` 矩阵**只声明跑手**（`ubuntu-26.04`、`ubuntu-26.04-arm`），每台机器先探测自己的 `platform.machine()` 与系统 `python3` 版本得出目标，再跑单测、锁齐备校验、`vendor_runtime`、分片构建 + schema 校验，并用 `check_site_packages.py` 在本机解释器下逐个真实 import 包内 `.so`；`x86_64` 那条腿额外做 Claude `plugin validate --strict`。如果某台机器的目标还没有对应锁文件，构建直接失败并打印 `lock_runtime.py` 生成命令，不会临时现算依赖。`release` job 只在 tag 或 `workflow_dispatch` 时运行。
- 发布：`release` job 作为唯一发布者（`concurrency` 组 `plugin-release-publish` 串行执行，避免并发上传互相覆盖），把各目标分片下载后用 `--merge` 合并，再统一上传 Release：
  - 打 `<插件名>-v<版本>` tag 时：校验 tag 与 `plugin-meta.json` 版本一致，给该 tag 的 Release 上传该插件**所有目标平台的 zip** 和 Claude 市场 zip。
  - 任何 tag 或 `workflow_dispatch` 时刷新滚动 Release `plugins-latest`：上传全部 zip（含各平台后缀包）与 `nopass-marketplace.json`，并**删除不在本次产物集合内的旧资产**（例如不带架构后缀的旧 fetch/git zip）。
  - 更新 `dist-agent-plugins`（按 release 主机架构取对应或 `any` 产物解包）与 `dist-claude-marketplace`（来自 x86_64 腿）两个分发分支；分发分支只承载单一架构的可读副本，分架构完整产物以 `plugins-latest` 的 zip 与清单为准。

## 安装

### Agent Plugins 客户端

从 Releases 或 `plugins-latest` 下载与机器架构、Python 版本匹配的 zip（带运行时依赖的插件为 `<插件名>-agent-plugins-<版本>-<arch>-cp<py>.zip`，通用插件无架构后缀），解压得到插件根目录（`plugin.json`、`mcp.json`、`skills/`、`assets/`），按客户端入口从本地目录安装；`dist-agent-plugins` 分支的 `<插件名>/` 目录是同一份内容。

### NoPass Agent

NoPass Agent 仓库不写死插件版本：它的`packaging/plugins-source.json`只指到本仓库的`plugins-latest`，打包时读这里的`nopass-marketplace.json`决定打哪些插件、哪个版本，按构建目标的 `arch`/`python` 在 `artifacts` 里选对应（或 `any` 兜底）的 zip，并按该条记录的 `sha256` 校验，详见 NoPass Agent 文档。

### Claude Code

```bash
/plugin marketplace add jshdcn/nopass-agent-plugins@dist-claude-marketplace
/plugin install anti-cheating-assistant@jshdcn-plugins
```

## 开源协议

[MIT](LICENSE)
