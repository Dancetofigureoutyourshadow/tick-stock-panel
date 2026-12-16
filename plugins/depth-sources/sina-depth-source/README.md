# 新浪五档盘口 · 免费数据源插件

独立数据源源码包，零主项目源码改动。请求方式来自 2026-11-18 盘中实测
（`https://hq.sinajs.cn/list=sh600000,sz000001`，无需 Key，
**必须携带 `Referer: https://finance.sina.com.cn/`**，客户端已内置）。

## 数据来源与口径

| 项 | 说明 |
| --- | --- |
| 接口 | 新浪公开行情 `hq.sinajs.cn/list=`，GBK 编码，`,` 分隔字段 |
| 能力 | 仅 `depth5`（五档买卖盘口），不接管其他数据路由 |
| 买盘 | 字段 10..19：量/价交替，买一 → 买五 |
| 卖盘 | 字段 20..29：量/价交替，卖一 → 卖五 |
| 量单位 | 接口为股，插件在边界 ÷100 换算为手；零股保留精确小数手 |
| 时间戳 | 字段 30 日期 + 字段 31 时间（北京时间）→ 毫秒 epoch；解析失败回退本机时间 |

- 涨停/跌停时对手方价量全零的盘口**按原样保留**，供面板封单判定（`ask1_vol == 0` / `bid1_vol == 0`）。
- 接受 `XXXXXX.SH` / `XXXXXX.SZ` / `XXXXXX.BJ`（北交所字段布局实测与沪深一致）；指数及格式不符的标的直接省略。
- 停牌、退市或字段无法解析的标的省略，不伪造盘口。
- 请求失败抛 `ProviderRequestError`，由面板按批隔离；**不跨源回退**。
- 实测与腾讯交叉核对一致：新浪买一 73700 股 == 腾讯 737 手。

## 限速与批量

- 内部按 60 只/批分片（保守值）；面板外层分批默认 100 只。
- 同一客户端串行锁，请求开始间隔至少 0.2 秒，超时 12 秒。
- 仅网络错误与 HTTP 5xx 重试一次（间隔 0.5 秒）；HTTP 429 立即报错不重试。
- `trust_env=False`，不受环境代理变量影响。

## 安装

需要主程序 `>=0.3.37,<0.4`、Python 3.11+、宿主已有 `httpx>=0.27`。

```bash
backend/.venv/bin/python depth-sources/sina-depth-source/build_package.py generated/sina-depth-1.0.0.zip
```

输出文件已存在时拒绝覆盖。ZIP 根目录仅含清单、客户端、Provider 和本文。
在「设置 → 导入与备份」导入 ZIP，到插件详情执行「试拉」（返回 0 条不算通过），
通过后勾选五档能力接管。安装本身不切换路由。

## 离线验证

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest depth-sources/sina-depth-source/tests -q
backend/.venv/bin/ruff check depth-sources/sina-depth-source
```

测试使用注入的假客户端与 `httpx.MockTransport`，不请求真实网络。

## 实测冒烟

```bash
backend/.venv/bin/python depth-sources/sina-depth-source/verify_live.py
```

默认小样本（≤10 只）真实请求一次，报告写入 `generated/sina-depth-live/`。
免费公开接口可能限流或调整字段；正式启用后如面板封单数据异常，先试拉复核。

## 本地验收结果（2026-11-18 盘中）

- 4 只样本真实请求：4/4 返回有效五档，约 0.1 秒。
- 60 只批量探测：60 请求 / 47 条有效行（其余为未知/退市代码），无风控拦截。
- 北交所 `bj920002`（万达轴承）返回完整五档，字段布局与沪深一致；
  买一 301 股与腾讯 3 手交叉吻合（快照时刻不同存在 tick 差）。
- 与腾讯交叉核对：五档价格一致；量差异来自约 3 秒的快照时间差，非口径错误。
- 离线测试 22 项通过，ruff 无告警。