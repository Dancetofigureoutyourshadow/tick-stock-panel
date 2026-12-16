# 五档盘口插件

两个互斥启用的免费 `depth5` 数据源源码包，均无需 API Key，只接管五档能力，
不影响实时快照、K 线、除权和财务路由。以下命令在仓库根目录执行。

| 子目录 | 接口 | 编码 / 分隔 | 量单位处理 | Referer | 离线测试 |
| --- | --- | --- | --- | --- | --- |
| [`sina-depth-source/`](./sina-depth-source/README.md) | `https://hq.sinajs.cn/list=` | GBK，`,` | 接口为股，插件边界 ÷100 换算为手 | 必需 `https://finance.sina.com.cn/`（客户端已内置） | 22 项 |
| [`tencent-depth-source/`](./tencent-depth-source/README.md) | `https://qt.gtimg.cn/q=` | GBK，`~` | 原生为手，直接透传 | 无特殊要求 | 21 项 |

字段排布不同（新浪买盘 10..19、卖盘 20..29 且**量/价交替**，时间戳为日期 + 时间两列；
腾讯买盘 9..18、卖盘 19..28 且**价/量交替**，时间戳为单列 `yyyyMMddHHmmss`），
解析后输出同一份面板五档契约（`BATCH = 60`），细节见各自 README。

## 共同口径

- 价格为原始价（元），量为「手」；科创板等不足一手的委托保留精确小数手，不向下取整。
- 涨停 / 跌停时对手方价量全零的盘口**按原样保留**，供面板封单判定（`ask1_vol == 0` / `bid1_vol == 0`）。
- 接受 `XXXXXX.SH` / `XXXXXX.SZ` / `XXXXXX.BJ`；指数与格式不符的标的直接省略。
  北交所字段布局与沪深一致，已实测（`92xxxx`）。
- 停牌、退市或字段无法解析的标的省略，不伪造盘口；面板按缺失处理。
- 请求失败抛 `ProviderRequestError`，由面板按批隔离，仅影响当批标的的封单/盘口刷新，**不跨源回退**。
- 内部按 60 只/批分片（面板外层分批默认 100 只）；同一客户端串行锁，请求开始间隔至少 0.2 秒，
  超时 12 秒；仅网络错误与 HTTP 5xx 重试一次（间隔 0.5 秒），HTTP 429 立即报错不重试；`trust_env=False`。

## 如何选择

`depth5_data_provider` 是单选。腾讯源单位为手、无请求头要求，实现更直接；
新浪源适合交叉核对，或在腾讯限流时替换。清单里两个包都建议**只启用一个**，
同时轮询两个免费源只会加倍风控与限流风险。

## 打包与启用

```bash
backend/.venv/bin/python plugins/depth-sources/tencent-depth-source/build_package.py generated/tencent-depth-1.0.0.zip
backend/.venv/bin/python plugins/depth-sources/sina-depth-source/build_package.py generated/sina-depth-1.0.0.zip
```

ZIP 根目录仅含清单、客户端、Provider 和各自 README；输出已存在时拒绝覆盖。
导入「设置 → 导入与备份」→ 插件详情「试拉」（返回 0 条不算通过）→ 勾选五档能力接管。安装本身不切换路由。

## 验证

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest \
  plugins/depth-sources/sina-depth-source/tests plugins/depth-sources/tencent-depth-source/tests -q
backend/.venv/bin/ruff check plugins/depth-sources
```

2026-11-18 实测：43 项离线测试通过（使用注入的假客户端与 `httpx.MockTransport`，不请求真实网络），ruff 无告警。

真实请求冒烟（默认小样本 ≤10 只，报告写入 `generated/`）：

```bash
backend/.venv/bin/python plugins/depth-sources/sina-depth-source/verify_live.py
backend/.venv/bin/python plugins/depth-sources/tencent-depth-source/verify_live.py
```

两源同日盘中交叉核对：五档价格一致，量差来自约 3 秒的快照时间差而非口径错误；
免费公开接口可能限流或改版，正式启用后如封单数据异常，先试拉复核。

包格式与 Provider 契约见 [../../docs/external-data-source-packages.md](../../docs/external-data-source-packages.md)、
[../../docs/plugin-development.md](../../docs/plugin-development.md)。
