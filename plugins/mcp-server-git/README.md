# mcp-server-git

官方`modelcontextprotocol/servers`中git参考服务器的NoPass Agent插件包装。

- 上游版本：2026.12.25
- 传输方式：stdio MCP
- 宿主机依赖：`git`命令
- 上游协议：MIT

## 安全说明

未配置`--repository`时，服务账号可触达的Git仓库都在作用域内。生产建议把启动参数改为：

```text
--repository /path/to/trusted/repository
```

`git_add`、`git_commit`、`git_reset`、`git_checkout`、`git_merge`属于变更操作；仓库hooks和配置可能执行程序。

## 依赖

运行时Python依赖放在插件`site-packages/`，启动脚本把该目录加入`PYTHONPATH`。原生wheel按构建架构锁定；跨架构构建时需要重新下载对应wheel并校验摘要。
