---
name: mcp-server-fetch
description: Use this plugin when the assistant needs to fetch a public URL and convert its HTML content to Markdown or plain text. The stdio MCP server rejects private, loopback and link-local destinations by default.
---

# Fetch MCP Server

本插件是按Debian/系统组件路线重写的fetch服务，以stdio MCP子进程运行，协议版本2026-07-28。

## 能力边界

- 只抓取公网URL；私有地址、回环地址和链路本地地址默认拒绝。
- 网络请求调用系统`curl`，不加载httpx/requests；HTML转Markdown只使用Python标准库。
- 不启动Node.js/Readability.js，不执行页面JavaScript。
- 单次请求超时默认20000ms；工具参数可在服务端允许范围内覆盖。
- 响应体上限5MiB。

## 运行方式

MCP工具由插件运行时按`mcpServers.fetch`拉起，模型不直接执行`bin/`脚本；插件源码位于`lib/`，运行时使用宿主机`python3`，不读取`site-packages/`，也不设置`PYTHONPATH`。
