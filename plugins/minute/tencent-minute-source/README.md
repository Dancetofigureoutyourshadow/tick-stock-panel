# 腾讯 1 分钟行情 · 免费数据源插件

独立数据源源码包，零主项目源码改动。只声明 `minute` 能力且仅支持 `freq="1m"`，
其他周期（5m/15m/30m/1h/…）由面板本地聚合，日 K、实时快照、五档和财务路由均不受影响。

## 数据来源与口径

| 项 | 说明 |
| --- | --- |
| 分钟 K | `https://ifzq.gtimg.cn/appstock/app/kline/mkline`，`param={code},m1,{YYYYMMDD}2359,300` |
| 成交额补充 | `https://web.ifzq.gtimg.cn/appstock/app/day/query?code={code}`（分时累计成交额逐分钟差分） |
| 能力 | 仅 `minute` / 仅 `1m`；`asset_type` 只接受 `stock`、`etf`、`index` |
| 代码映射 | `000001.SZ` → `sz000001`；资产类型按调用方显式传入，不凭代码格式猜测 |
| 输出字段 | `symbol / datetime / open / high / low / close / volume / amount`（`datetime` 为 `Datetime("us")`） |
| 单位 | 成交量为手、成交额为元，价格为原始价，时间为北京时间墙钟（naive） |
| 每日根数 | 保留 `09:30` 集合竞价与 `15:00` 收盘记录，完整交易日 241 根；`13:00` 是重复边界快照，不作为独立分钟 K |
| 历史深度 | `Provider.minute_history_days = 22`（交易日），按交易日向前分页，上限 `MAX_PAGES = 32`；实际范围以腾讯返回为准 |

- 交易时段判定为 `09:30–11:30` 与 `13:01–15:00`（北京时间墙钟），`11:31–13:00` 与 `15:00` 之后的记录直接丢弃。
- 同一时间戳出现内容不同的重复记录时整批报错，不择一保留。
- 成交额只在严格对齐时写入：相邻交易分钟的累计量差分 == 该分钟 `volume`、累计价 == 该分钟 `close`，
  且 `amount` 落在 `low..high × volume × 100`（±0.01）区间内；`volume == 0` 时要求 `amount == 0`。
  任一条件不满足则留空，**不估算、不按比例分摊**（指数不校验价格区间）。
- 成交额端点失败时保留 OHLCV 并记 warning，`amount` 为空、面板均价线降级为 `—`。
- 北交所暂无完整分钟 K：跳过并记录提示，不伪造 OHLC；试拉对 `.BJ` 直接返回错误原因。

## 失败与限速

- `freq != 1m`、`asset_type` 不支持、代码格式不符（如 `000001`、`000001.HK`）、
  起始时间晚于截止时间：抛 `ProviderRequestError`，**不发起任何网络请求**。
- 字段异常、非有限值、OHLC 自相矛盾、分页返回截止日期以后的数据、达到分页上限：报错，不把失败伪装成合法空数据。
- 使用 5 个 worker 持续取任务；任一请求完成就补入下一个标的或该标的的前一页，不等待固定大小的一组结束，也不提交无界任务队列。
- 5 个 worker 共用容量为 1、补充速率为每秒 5 个令牌的令牌桶，超时 12 秒；网络错误或 HTTP 5xx 的短暂失败最多额外重试一次，间隔 0.5 秒。429 使用独立计数，每次都等待 10 秒后重试。
- 每次 HTTP 429 或限流异常均固定等待 10 秒后继续重试；不会因固定次数耗尽而取消全局任务。用户取消时等待可中断，并保留续拉断点。`trust_env=False`，不受环境代理变量影响。
- `iter_minute` 每完成一组的一个日期就流式交付，单帧不超过 `OUTPUT_ROWS = 50_000` 行；宿主逐帧落盘。
- `on_chunk_done` 在调用线程执行，取消异常原样上抛；等待限流/重试的线程立即退出，已发出的请求等待返回或超时后释放线程。

## 断点续拉

- 面板历史落盘同步走 `iter_minute`：按股票、ETF 分别读取本地日期分区的 `symbol/datetime`，历史日已有全部 240 个常规交易分钟时不再向腾讯请求。重复时间戳不算补齐，缺根日期重新拉取。
- 当天数据始终刷新，不以盘中的暂存结果判为完成；指数没有本地分钟落盘，不使用该续拉逻辑。
- 未完成时间窗原子记录在 `data/plugin_cache/tencent_minute/resume/`。中断后用相同标的集合和资产类型继续同步，会恢复原窗口并跳过已落盘的完整历史日；成功结束后移除该记录。
- 完整性只依据正式分钟分区，不以请求已发出、进度百分比或断点文件代替入库成功；插件不写正式分钟表，仍由宿主负责写锁、合并及查询视图刷新。
- `get_minute` 是完整返回的取数接口，不跳过本地数据；插件试拉和分时图直接取数保持原契约。
- 当前续拉读取宿主的 `date=YYYY-MM-DD/*.parquet` 布局；升级宿主改变分区格式时需要重新验证。空响应、停牌或只有部分分钟的日期不会被标为完整。

## 清单与依赖

`plugin.yaml`：`name: tencent_minute`、`version: 1.1.4`、`plugin_api_version: 1`、
`runtime: none`、`entry: provider:Provider`、`datasets: [minute]`、
`requires_app: '>=0.3.37,<0.4'`、`requires_python: '>=3.11'`、
`requires: ['httpx>=0.27', 'polars>=1.44,<1.45']`。

与五档、财务包不同，本清单**没有** `check: provider:availability`：无 Key、无本地凭据，
就绪与否由宿主能力检测和试拉结果判定。

## 打包与安装

在仓库根目录执行：

```bash
backend/.venv/bin/python plugins/minute/tencent-minute-source/build_package.py generated/tencent-minute-1.1.4.zip
```

成品 ZIP 根目录仅包含 `plugin.yaml`、`provider.py`、`client.py`、`README.md`，不包含测试、缓存或额外目录层。
直接导入构建好的 ZIP，无需手动压缩。同版本内容不能覆盖已安装包，更新必须使用新版本号。

面板「设置 → 导入与备份」导入 ZIP → 插件详情「试拉」（返回 0 条不算通过）→ 勾选分钟能力接管。
安装本身不切换路由；生效源见 `/api/settings/capability-matrix` 的 `minute_data_provider`。
`minute_history_days = 22` 会让前端分时档位与默认窗口按浅源收窄。

包格式与运行环境边界见 [docs/external-data-source-packages.md](../../../docs/external-data-source-packages.md)，
Provider 契约见 [docs/plugin-development.md](../../../docs/plugin-development.md)。

## 离线验证

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest plugins/minute/tencent-minute-source/tests -q
backend/.venv/bin/ruff check plugins/minute/tencent-minute-source
```

2026-11-20 实测：53 项插件测试通过，ruff 无告警。测试使用假客户端与 `httpx.MockTransport`，
覆盖标准 241 根整日、分页与停止条件、时区与成交额口径、北交所跳过、五路同日并发、
令牌桶节奏、每次 429 等待 10 秒后持续重试、有界任务与输出、调用线程取消、
完整/缺根/重复分钟判定、股票与 ETF 隔离、
当天刷新、重启后恢复原时间窗，以及「安装 ZIP → 宿主同步 → 失败后已写数据可查询 → 续拉」契约。

2026-11-20 真实接口小样本：平安银行、贵州茅台、沪深 300 ETF，2026-11-18 至 2026-11-19，
串行与并发各 9 次请求、1,446 根，全部字段完全一致；耗时分别为 1.715 秒与 1.767 秒。
该环境请求延迟低于 0.2 秒节流间隔，样本没有明显提速；并发主要用于重叠较慢的网络请求，
续拉则直接减少完整历史日的重复请求。不据此承诺固定加速倍数。

## 已知限制

- 上述实测是有限标的与日期的验证，历史深度、限流阈值与字段布局仍以腾讯实际返回为准。
- 免费公开接口可能限流或改版；失败按批隔离，不跨源回退，也不消耗 TdxQuant 积分。
- 成交额是可选补充：较早日期或未通过对齐校验的分钟为空，不影响 OHLCV 与量的可用性。
- 与 `plugins/web/kit-service/` 无耦合：KiT 服务自带新浪 1m 客户端，不走本插件。
