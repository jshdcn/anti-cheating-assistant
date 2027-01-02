---
name: mcp-server-fetch
description: Use this plugin when the assistant needs to fetch a public URL and convert its HTML content to Markdown or plain text. The stdio MCP server rejects private, loopback and link-local destinations by default.
---

# Fetch MCP Server

本插件包装官方`mcp-server-fetch`2026.12.25，以stdio MCP子进程运行。

## 能力边界

- 只抓取公网URL；私有地址、回环地址和链路本地地址默认拒绝。
- 不启动Node.js/Readability.js，使用上游纯Python提取路径。
- 单次请求超时默认20000ms；工具参数可在服务端允许范围内覆盖。
- 不执行页面JavaScript。

## 运行方式

MCP工具由插件运行时按`mcpServers.fetch`拉起，模型不直接执行`bin/`脚本；`site-packages/`由插件包自带，`PYTHONPATH`通过`${PLUGIN_ROOT}/site-packages`注入。
