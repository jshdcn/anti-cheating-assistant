# mcp-server-fetch

官方`modelcontextprotocol/servers`中fetch参考服务器的NoPass Agent插件包装。

- 上游版本：2026.12.25
- 传输方式：stdio MCP
- 启动参数：`--no-readability-js --timeout-ms 20000`
- 上游协议：MIT

## 安全说明

- 默认拒绝私有、回环和链路本地地址；重定向逐跳检查。
- 不启动Node.js，避免首次使用联网安装Readability.js依赖。
- 不执行页面JavaScript。

## 依赖

运行时Python依赖放在插件`site-packages/`，启动脚本把该目录加入`PYTHONPATH`。原生wheel按构建架构锁定；跨架构构建时需要重新下载对应wheel并校验摘要。
