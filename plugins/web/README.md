# Web 边车服务

这里存放以**独立进程运行、通过面板「扩展页面 → URL 嵌入」接入**的服务，
不是数据源 ZIP 源码包：不声明 `datasets`、不参与能力路由矩阵、不注册 provider。
主项目源码零改动，服务停掉只会让对应嵌入页不可用，不影响行情、策略和回测主流程。

| 子目录 | 说明 |
| --- | --- |
| [`kit-service/`](./kit-service/README.md) | KiT（K 线扩散 Transformer）预测服务，FastAPI，默认监听 `127.0.0.1:8817` |

## 接入方式

面板 → 设置 → 页面管理 → 扩展页面 → 新建，模板选「URL 嵌入」、地址填服务首页
（如 `http://127.0.0.1:8817/`），保存后侧栏出现对应菜单。
面板以 HTTPS 提供时，浏览器会拦截 `http://127.0.0.1` 的混合内容 iframe，
处理办法见 kit-service README 第 4 节。

## 与主程序的边界

- 只通过面板 **Open API**（Bearer Token）读取行情：`read:market` 足够，仅写回扩展表时才需要 `write:ext`。
  凭据由面板「设置 → 开放接口」签发，服务不复用面板内部对象或 `data/` 目录。
- 写回只允许落在自己的扩展表，且只写锚点日及以前的预测结果，避免未来函数；默认关闭（`WRITEBACK=false`）。
- 每个服务自带 `pyproject.toml` / `uv.lock` 与独立 `.venv`，与后端 `uv` 环境互不影响；
  端口、权重和缓存目录都在自己目录内（`ckpt/`、`results/`、`data/`）。
- 数据口径仍需与面板契约一致：日 K 用前复权 `close/open/high/low`、不混 `raw_*`，
  分钟 K 时间为北京时间墙钟。校验集中在 kit-service 的 [app/adapter.py](./kit-service/app/adapter.py)。

## 许可

`kit-service/vendor/` 内的 KiT 上游为 **AGPL-3.0**，因此本目录整体作为独立模块存在：
不要把它的代码复制进面板仓库主体，对外提供网络服务时需按 AGPL 提供对应源码。
权重与数据的许可遵循上游 Hugging Face 仓库说明。

## 验证

kit-service 有自己的工具链（Python 3.11–3.12），命令在其 README 第 7 节，本目录不再重复。
注意：用**仓库根**的 ruff 配置整体检查会命中 `kit-service/scripts/calibrate.py`
先插入 `sys.path` 再导入造成的 3 处既有 `E402`，请在 kit-service 目录内使用它自己的配置。
