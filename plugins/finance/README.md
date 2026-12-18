# 财务插件

财务能力（`financial`）的数据源源码包。这里保留独立的巨潮股本插件，并新增组合 baostock、巨潮和扶摇的合并财务插件。两者均可单独安装和选择；以下命令在仓库根目录执行。

| 子目录 | 能力 | 来源分工 |
| --- | --- | --- |
| [`cninfo-share-source/`](./cninfo-share-source/README.md) | `financial` | 股本 `shares` 取巨潮 `p_stock2215`；核心指标、利润表、资产负债表、现金流量表委托当前注册的扶摇 `fuyao` |
| [`merged-finance-source/`](./merged-finance-source/README.md) | `financial` | 自包含巨潮股本与 baostock 实现；`shares` 只取内置巨潮，其他四表以扶摇为主、内置 baostock 补充 |

## 为什么股本要单独换源

历史股本决定历史换手率，是少数会改变**已有回测与筛选结果口径**的财务字段
（见 [../../CONTRIBUTING.md](../../CONTRIBUTING.md) 第 3.4 节）。
巨潮 `p_stock2215` 提供带公告日的股本变动事件，因此：

- `total_shares` = `F003N × 10000`（公司总量，A/H 公司可能含 H 股，沿用项目当前口径）；
  `float_shares` = `F022N × 10000`（流通 A 股，不用可能含 B/H 股的 `F021N`），单位均为股。
- `change_date` 来自 `VARYDATE`，`announce_date` 来自 `DECLAREDATE`；公告日缺失保留为空，
  `period_end` 为空，不用报表期冒充，也不把未来记录回填到过去。
- 保留同一变动日的不同公告版本；同键数值冲突直接失败，不合成混合记录。
- 输出保留 2020 年以来事件 + 此前最新可靠期初基准 + 迟到公告；`latest_only=True` 也返回完整保留历史。
- 数据质量是**重建级**，不保证保存了原始公告当时的全部版本；请求成功返回零条与网络失败严格区分，
  试拉返回 0 条不算验证通过。

## 委托关系与失败语义

独立的 `cninfo-share-source` 保持既有规则：股本事件来自巨潮，非股本四表明确委托扶摇，失败不切换来源。
新增的 `merged-finance-source` 在安装包内自带巨潮股本与 baostock 实现，只继续调用宿主保留的扶摇：
股本事件只走内置巨潮；metrics 和三张报表采用「扶摇优先、内置 baostock 补充」的确定顺序，
重叠字段冲突保留扶摇值并留下来源说明。
插件缺失、失败、空结果和超时会记录在状态字段中，不跨财务表回退，也不改变五档/分钟/K 线路由。
路由字段为 `financial_data_provider`。

## 前置条件与安装

1. 宿主需支持股本事件契约 `SHARE_EVENT_SCHEMA_VERSION = 1`：清单声明 `requires_app: '>=0.3.24'`，
   并由 `check: provider:availability` 只做**本地**检查（宿主契约版本 + 系统 `openssl` 是否存在），
   旧宿主会拒绝启用且提示「请先更新并手动重启主程序」；该检查不发慢网络请求。
2. 先完成宿主的股本兼容更新，并由用户**手动重启服务**；重启前不在旧进程里切换路由。
3. 依赖：Python 3.11+、宿主已有 Polars、系统 `openssl`（用于巨潮 `getResCode1` 校验头，AES-128-CBC）。
   巨潮股本无需账号或 Token；扶摇继续使用既有 Key 与配置。

```bash
backend/.venv/bin/python plugins/finance/cninfo-share-source/build_package.py generated/cninfo-shares-1.0.0.zip
```

ZIP 根目录仅含清单、客户端、Provider 和子包 README；输出已存在时拒绝覆盖。
导入「设置 → 导入与备份」→ 插件详情「试拉」→ 选择财务能力接管。
安装本身不切换路由，也不会启动全市场同步；正式同步沿用现有股本同步入口。

## 内存、限速与原始响应

- 同步优先使用可选的 `iter_financials`，一次只返回一只股票的帧，由宿主逐批暂存和发布；
  `get_financials` 为兼容方法，会汇总指定股票的帧，适用于有界批次。
- 同一客户端串行锁，请求开始间隔至少 1 秒；默认超时 15 秒、最多 2 次额外重试（退避 ≤4 秒），
  仅网络错误、HTTP 429 和 5xx 可重试。
- 单次响应最多 2 MiB、最多 10000 条；显式截断或返回条数不符会失败。
  巨潮未文档化分页，因此条数校验不能证明全市场历史绝无漏项。
- 原始响应逐次写入插件自己的缓存目录，正常位于运行数据目录 `plugins/cninfo_shares/cache/raw/`，
  可用 `CNINFO_SHARES_CACHE_DIR` 指定独立目录（测试应使用临时目录）。
  缓存不落临时校验头、扶摇 Key 或完整请求配置；插件自身不把缓存当作最新数据，每轮仍检查完整单股历史。
  同步断点与正式股本表的原子发布由宿主负责。

## 验证

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest plugins/finance/cninfo-share-source/tests -q
backend/.venv/bin/ruff check plugins/finance/cninfo-share-source
```

2026-11-18 实测：31 项离线测试通过（注入假客户端，不请求真实网络、不修改正式数据或服务），ruff 无告警。
测试覆盖同步失败、跨股票范围重试、重启后待重算、损坏状态、同键与跨来源冲突、保留历史规则等路径。

真实采集的四股样本、全市场串行规模、耗时与峰值内存记录在子包 README
「本地验收结果（2026-11-17）」，原始报告位于 `generated/cninfo-integration/`。
冒烟脚本：`backend/.venv/bin/python plugins/finance/cninfo-share-source/verify_live.py`。

包格式与 Provider 契约见 [../../docs/external-data-source-packages.md](../../docs/external-data-source-packages.md)、
[../../docs/plugin-development.md](../../docs/plugin-development.md)。
