---
name: mcp-server-git
description: Use this plugin when the assistant needs to read Git repository status, history, diffs, branches, remotes, or perform allowed Git changes through the stdio MCP server.
---

# Git MCP Server

本插件包装官方`mcp-server-git`2026.12.25，以stdio MCP子进程运行。

## 能力边界

- 读取类工具包括状态、日志、diff、文件内容、分支和远端信息。
- 写入类工具包括暂存、提交、重置、切换分支和合并；仓库钩子和配置可能执行程序。
- 未在启动参数锁定`--repository`时，服务账号可触达的Git仓库都在作用域内；生产使用前应通过`--repository`限定可信仓库。
- 宿主机必须已安装`git`；Python依赖放在插件`site-packages/`。

## 运行方式

MCP工具由插件运行时按`mcpServers.git`拉起，模型不直接执行`bin/`脚本；`site-packages/`由插件包自带，`PYTHONPATH`通过`${PLUGIN_ROOT}/site-packages`注入。
