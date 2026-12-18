# 合并财务插件

`merged_finance_source` 是一个可独立安装的财务 Provider。ZIP 内直接包含 `baostock_provider.py`、`cninfo_provider.py` 和 `cninfo_client.py`，按财务表组合包内实现与宿主保留的内置 `fuyao`。它不修改原插件源码、版本、凭据或默认路由。

| 财务表 / 方法 | 来源与优先级 | 行为 |
| --- | --- | --- |
| `shares` | 包内巨潮 | 唯一来源。其公告日股本变动事件符合宿主事件表契约；缺失、超时、失败或部分标的返回时 fail-closed，不用季度股本回退。 |
| `metrics`、`income`、`balance_sheet`、`cash_flow` | 宿主内置 `fuyao` → 包内 baostock | 两个来源都查询。扶摇优先；包内 baostock 补充其缺少的报告期和字段。相同字段冲突时保留扶摇值并写入冲突清单。 |
| `fetch_valuations(...)` | 包内 baostock | 执行历史日频估值采集，并标记 `source_provider` 与来源状态。 |
| `fetch_financial_quarters(...)` | 包内 baostock | 执行带公告日/报告期的季度探针，并标记 `source_provider` 与来源状态。 |

只有 `fuyao` 通过宿主公开的 `get_provider("fuyao")` 解析，它是宿主保留的内置来源；合并插件不会关闭该共享实例。`baostock_source` 和 `cninfo_shares` 仅作为诊断字段中的来源标识保留，包内 baostock 与巨潮实例从不向宿主 registry 查询这两个名称。旧 `baostock_source` 与 `cninfo_shares` 外置插件无需安装或启用，可以直接卸载。

## 安装和启用

按正常外置数据源包流程生成 ZIP 并导入。运行依赖是宿主已有的 `polars`、后端 Python 环境中的 `baostock>=0.9.4,<0.10`，以及供巨潮请求校验头使用的系统 `openssl`；ZIP 安装不会自动安装 Python 包。宿主应保留可用的内置 `fuyao` 及其 Key，以便四张报告表使用主来源。若 `fuyao` 缺失或不可用，股本与包内 baostock 扩展仍可工作，报告结果会标记为 `degraded`，`source_statuses_json` 中 `fuyao` 为 `missing`；没有其他来源返回数据时会显式失败，不会误报 `ok`。最后仅在「财务」能力中选择「合并财务插件」。安装本插件不会自动切换能力或触发数据同步。

```bash
backend/.venv/bin/python plugins/finance/merged-finance-source/build_package.py /tmp/merged-finance-source-1.0.0.zip
```

## 来源、状态和限制

非空结果保留 `source`、`source_provider`、`provider_status`、`source_statuses_json`、`source_by_field_json`、`source_conflicts_json` 和 `degradation_reason`。这些诊断字段随财务行、估值行和季度探针行写入，与标准财务字段并存。`degradation_reason` 是 `source:status` 列表，完整细节在 `source_statuses_json`，同键不同值的保留值与忽略值在 `source_conflicts_json`。股本的 `source` 保留巨潮端点标识 `cninfo:p_stock2215`，另用 `source_provider=cninfo_shares` 标记内置来源标识。

`get_last_status()` 可读取最近一次逐表状态；设置页试拉的 `test_dataset('financial')` 返回表路由及指标表状态。状态包括 `ok`、`degraded`、`empty`、`missing`、`failed` 和 `timeout`。发生可识别的异常时，异常类型会被记录而不回显原始 URL、请求头或凭据。扶摇和 baostock 的现有 Provider 有些路径会把单股请求错误软化为空 DataFrame，因此只能报告 `empty_or_soft_failure`，不能从其现有接口区分合法无数据和被软化的失败；这类结果不会被标记为 `ok`。

合并不会把财务表之间的能力互相回退：`shares` 不调用扶摇或 baostock；baostock 的估值扩展函数也只走包内 baostock。扶摇和 baostock 重叠时使用明确优先级，冲突不会静默覆盖。巨潮原始响应默认缓存到 `data/plugins/merged_finance_source/cache`（可用 `CNINFO_SHARES_CACHE_DIR` 覆盖），与旧插件目录相互独立。

离线测试使用假 baostock SDK、假巨潮 HTTP 响应和仅注册 `fuyao` 的干净宿主，安装并执行实际 ZIP 内模块，不需要真实凭据，不进行网络访问或全市场同步。插件包仍受宿主 Python 插件权限约束，不是安全沙箱。
