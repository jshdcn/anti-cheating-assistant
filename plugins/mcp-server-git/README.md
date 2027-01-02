# mcp-server-git

NoPass Agent 的 git 插件，按 Debian/系统组件路线重写，不再走 PyPI。

- 传输方式：stdio MCP（协议版本2026-07-28）
- 运行入口：`bin/mcp-server-git`，使用宿主机`python3`
- Git命令：系统`git` CLI，不加载GitPython
- 协议层：插件内标准库实现，不依赖MCP SDK、pydantic或click
- 启动参数：`--transport stdio`

## 安全说明

未配置`--repository`时，服务账号可触达的Git仓库都在作用域内。生产建议把启动参数改为：

```text
--repository /path/to/trusted/repository
```

`git_add`、`git_commit`、`git_reset`、`git_checkout`、`git_merge`属于变更操作；仓库hooks和配置可能执行程序。`git_commit`以`--no-verify`提交；GitPython的`skip_hooks`语义与系统`git commit`的`post-commit`钩子存在细微差异。

## 宿主依赖

只需要宿主机的`python3`和`git`，不需要安装任何Python第三方包，也不需要在插件里打包`site-packages/`。
