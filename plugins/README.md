# plugins — 独立扩展源码目录

这里存放**不改面板主程序源码**就能接入的独立扩展：数据源插件源码包和边车服务。
主项目只通过既有扩展点（能力路由矩阵、扩展页面 URL 嵌入）与它们交互，
因此插件失败不影响主流程，上游升级也不会覆盖这里的文件。

与 `backend/app/plugins/` 的区别：后者是随主程序一起发布的**内置插件**目录
（当前为 `fuyao`、`tdxquant`，由代码 `entry: app.plugins.*` 加载）；
本目录是需要单独打包安装或单独启动进程的**外部扩展源码**，清单里的 `entry` 相对于包根目录。

## 目录

| 路径 | 形态 | 能力 / 接入方式 |
| --- | --- | --- |
| [`depth-sources/`](./depth-sources/README.md) | 数据源插件源码包 ×2 | `depth5`：新浪、腾讯两个免费五档盘口源 |
| [`finance/`](./finance/README.md) | 数据源插件源码包 ×1 | `financial`：巨潮股本 + 扶摇四表 |
| [`minute/`](./minute/README.md) | 数据源插件源码包 ×1 | `minute`：[腾讯 1 分钟 K](./minute/tencent-minute-source/README.md)（浅源，约 22 个交易日） |
| [`web/kit-service/`](./web/kit-service/README.md) | 边车服务 | 扩展页面 URL 嵌入：KiT 预测，独立进程 `:8817` |

## 数据源插件的共同约定

每个源码包目录都是「清单 + 实现 + 测试」的最小集合：

```text
<plugin>/
├── plugin.yaml         # 清单：name / version / datasets / entry / requires_* 等
├── provider.py         # Provider 实现（单位、时区、代码格式在插件边界内转换）
├── client.py           # 取数客户端（限速、重试、响应结构校验）
├── build_package.py    # 打可安装 ZIP，仅包含清单、源码和说明
├── verify_live.py      # 可选：小样本真实请求冒烟
└── tests/              # 离线测试：假客户端或 httpx.MockTransport，不请求真实网络
```

- 只声明真实能提供的数据集；未声明的能力由宿主按注册表回退默认来源，**插件内部不做跨源回退**。
- 数据边界口径由插件自己负责：五档量为「手」、分钟 `datetime` 为北京时间墙钟、股本单位为「股」，
  宿主不会替插件转换（详见 [../CONTRIBUTING.md](../CONTRIBUTING.md) 第 3、4 节）。
- 取数失败抛 `ProviderRequestError`，并与「请求成功但零条」严格区分：试拉返回 0 条不算验证通过。
- 免费公开源统一限速：客户端串行锁、最小请求间隔、有界重试、HTTP 429 立即报错、`trust_env=False`。
- 实现可选的 `test_dataset(dataset, symbols)` 供面板详情区逐项试拉，且不做全历史同步。

## 打包与安装

1. 打 ZIP：`backend/.venv/bin/python <plugin>/build_package.py generated/<name>-<version>.zip`。
   清单与源码位于 ZIP 根目录，不额外包一层；输出文件已存在时拒绝覆盖，并打印 sha256。
2. 面板「设置 → 导入与备份」导入 ZIP（预览只解析清单，不执行包内 Python）。
3. 插件详情执行「试拉」，通过后在详情区勾选需要接管的能力。
   **安装、配置 Key、试拉都不会自动切换路由。**
4. 已安装外部包位于运行数据目录 `data/plugins/<name>/versions/<version>/`，激活状态在 `state.json`；
   更新与版本回退在完整重启后生效，设置页「重新加载」不会应用待生效更新。

包格式、清单字段与运行环境边界见
[../docs/external-data-source-packages.md](../docs/external-data-source-packages.md)，
Provider 契约与数据集语义见
[../docs/plugin-development.md](../docs/plugin-development.md) 和
[../docs/custom-data-source.md](../docs/custom-data-source.md)。

## 路由与验证

生效源可在能力矩阵确认（`/api/settings/capability-matrix`，注册表在
`backend/app/data_providers/capabilities.py`）：本目录的包分别对应
`depth5_data_provider`、`financial_data_provider`、`minute_data_provider`。

一次跑完全部数据源插件的离线测试（在仓库根目录执行）：

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest \
  plugins/minute/tencent-minute-source/tests \
  plugins/depth-sources/sina-depth-source/tests \
  plugins/depth-sources/tencent-depth-source/tests \
  plugins/finance/cninfo-share-source/tests -q
backend/.venv/bin/ruff check plugins/minute plugins/depth-sources plugins/finance
```

2026-11-18 实测：114 项离线测试全部通过（tencent-minute 40、sina-depth 22、tencent-depth 21、cninfo 31），
上述 ruff 范围无告警。`web/kit-service/` 使用自己的 `uv` 环境，验证命令见其 README；
用根配置对它整体 `ruff check` 会在 `scripts/calibrate.py` 报 3 处既有 `E402`
（该脚本先插入 `sys.path` 再导入），本次未改动。

各包的实测数据、验收结果和剩余风险写在自己的 README 里，本文件只保留跨包的共性约定。
