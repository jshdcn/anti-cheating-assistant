# mcp-server-fetch

NoPass Agent 的 fetch 插件，按 Debian/系统组件路线重写，不再走 PyPI。

- 传输方式：stdio MCP（协议版本2026-07-28）
- 运行入口：`bin/mcp-server-fetch`，使用宿主机`python3`
- 网络命令：系统`curl`
- HTML转Markdown：插件内标准库实现，不依赖`beautifulsoup4`、`markdownify`、`readabilipy`、`httpx`或MCP SDK
- 启动参数：`--no-readability-js --timeout-ms 20000`

## 安全说明

- 默认拒绝私有、回环和链路本地地址；重定向逐跳检查并重新校验目标地址。
- 遵循`robots.txt`，支持`--ignore-robots-txt`；支持`--allowed-hosts`。
- 不启动Node.js，不执行页面JavaScript。
- 单次响应体上限5MiB。

## 宿主依赖

只需要宿主机的`python3`和`curl`，不需要安装任何Python第三方包，也不需要在插件里打包`site-packages/`。
