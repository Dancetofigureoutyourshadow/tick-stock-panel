# kit-service — KiT 预测（独立模块）

把 [KiT](https://github.com/Luciferbobo/KiT)（K 线扩散 Transformer）以**独立进程 + URL 嵌入页**的方式接到 Tick Stock Panel，**不修改面板任何源码**。

```
面板侧栏「KiT 预测」→ 扩展页面(URL 嵌入) → iframe
        │
        └─ 本服务 FastAPI :8817
             ├─ 面板 Open API（Bearer Token，只读行情）
             ├─ vendor/KiT（固定 commit，进程内 import）
             └─ ckpt/（284M 权重 + stats） / results/（npz + sqlite 缓存）
```

## 1. 安装

```bash
cd kit-service
uv sync                      # Python 3.12
./scripts/bootstrap.sh       # 拉取 KiT@78acec5 + 权重 + stats + demo 数据
```

`bootstrap.sh` 从 `hf-mirror.com` 下载（可用 `HF_ENDPOINT` 覆盖），校验权重 sha256，重复运行会跳过已有文件。

## 2. 面板 Token

面板 → 设置 → 开放接口 → 新建 Token，勾选：

- `read:market`（必需：日 K / 分钟 K / 指数日 K / 标的搜索）
- `write:ext`（仅当开启写回时需要）

标的搜索先查面板 `instruments` 维表（带名称），再用 `/api/screener/market-snapshot` 补齐全市场 symbol（快照缓存 10 分钟），因此面板维表缺少某个交易所时仍可按代码搜到全部标的；名称一栏为空时直接输入完整代码（如 `000001.SZ`）即可。

分钟 K 默认由新浪公开接口提供（`MINUTE_SOURCE=auto`），**不需要面板 Token**；面板只承担日 K、交易日历和标的搜索，未设访问密码时本机可匿名读取。面板 `minute-range` 仅在 `MINUTE_SOURCE=panel` 或新浪失败且尺度为 `1m/5m` 时作为回退。

## 3. 配置与启动

```bash
cp .env.example .env
# 编辑 .env：PANEL_BASE_URL / PANEL_TOKEN
./scripts/run.sh             # http://127.0.0.1:8817
```

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PANEL_BASE_URL` | `http://127.0.0.1:3018` | 面板后端地址（直连，忽略 `HTTP(S)_PROXY`） |
| `PANEL_TOKEN` | 空 | Open API Token；缺失时接口返回可读的 401 提示 |
| `PORT` / `HOST` | `8817` / `127.0.0.1` | 监听地址 |
| `DEVICE` | `auto` | `auto` 按 `cuda → mps → cpu` 选择；CPU 推理明显更慢 |
| `MINUTE_SOURCE` | `auto` | `auto`=新浪优先、面板回退；`sina`=只读新浪；`panel`=只读面板 minute-range（≤20 日） |
| `DEFAULT_PATHS` / `DEFAULT_STEPS` | `64` / `32` | 采样路径数 / 积分步数 |
| `WRITEBACK` | `false` | Phase 3：把 1d 预测写入扩展表 |

模型在服务启动后**后台加载**，期间 `/healthz` 的 `model_loaded=false`，预测请求会等待加载完成（失败返回 503 并给出原因）。

`run.sh` 可重复执行：会先停掉本目录启动的旧实例再启动新的；若端口被其他程序占用则只报错退出，不会误杀。显式环境变量（如 `PORT=9000 ./scripts/run.sh`）优先于 `.env`。

默认 `64 paths × 32 steps` 在 MPS 上单次约 1–2 分钟（CPU 更慢）；快速验证可把「高级参数」调成 8 paths / 4 steps（约数秒），或设置 `DEFAULT_PATHS` / `DEFAULT_STEPS`。

## 4. 嵌入面板（零源码改动）

面板 → 设置 → 页面管理 → 扩展页面 → 新建：

- 菜单名：`KiT 预测`
- 模板：`URL 嵌入`
- 地址：`http://127.0.0.1:8817/`

保存后侧栏出现「KiT 预测」，iframe 内可直接选股、选尺度、选锚点日并预测。

> **HTTPS 面板注意**：如果面板以 HTTPS 提供，浏览器会拦截 `http://127.0.0.1` 的混合内容 iframe。此时给本服务配 HTTPS，或直接用页面右上角「新窗口打开」访问 `http://127.0.0.1:8817/`。

## 5. 支持范围

| 尺度 | 上下文 / 预测 | 所需 1m 历史 | 数据来源 | 状态 |
| --- | --- | --- | --- | --- |
| `1d` | 250 / 20 | — | 面板 `/api/kline/daily`（前复权） | ✅ |
| `1m` | 1200 / 120 | 5 个交易日 | 新浪 1m（约 9 个交易日 / 1970 根） | ✅ EMA 预热偏短，会提示 |
| `5m` | 960 / 96 | 20 个交易日 | 新浪 1m 聚合；不足时回退面板 1m | ⚠️ 新浪 1m 深度不够，需面板有 20 日 1m 缓存 |
| `15m` | 800 / 64 | 50 个交易日 | 新浪 1m 聚合 | ❌ 1m 源深度不足 |
| `30m` | 640 / 40 | 80 个交易日 | 新浪 1m 聚合 | ❌ 1m 源深度不足 |
| `1h` / `2h` | 400 / 20、360 / 20 | 100 / 180 个交易日 | 新浪 1m 聚合 | ❌ 1m 源深度不足 |

聚合逻辑对全部尺度都已实现；能否使用只取决于 1 分钟源能提供多少历史。

数据口径（[app/adapter.py](app/adapter.py) 集中校验）：

- 日 K 时间统一为 15:00；价格使用前复权 `close/open/high/low`，不混用 `raw_*`；
- 外部源只提供 **1 分钟** K，`5m/15m/30m/1h/2h` 全部由服务按 A 股时段本地聚合（剔除午休、收盘打点）；
- 新浪分钟价为**不复权**，服务按日期用面板日 K 的 `close / raw_close` 因子对齐到前复权；面板日 K 不可用时回退原始价格并给出 warning；
- 新浪 `1m` 缺少收盘集合竞价的 `14:58/14:59`，服务用 `14:57` 收盘价补两根零成交量平盘 K，保持每日 240 根；
- 数据源返回的首尾不完整交易日会被丢弃；中间缺失/停牌日直接拒绝；
- 锚点日前必须恰好有 `Lc` 根连续交易日 K 线，**不足时拒绝**而不是补零；
- 未来时间戳来自面板交易日历（指数日 K，失败回退 `data/trade_dates.csv`）；
- 成交量单位不影响模型特征（`v=ln((V+1)/(EMA+1))`），但同一请求内不会混源。

已知限制：

- 新浪 1m 单次最多 1970 根（约 9 个交易日），所以当前真正可稳定使用的是 `1m`；`5m` 需要面板本地有 20 日 1m 缓存。
- 新浪接口为公开非承诺接口，可能限流或改版；失败时 `auto` 会对 `1m/5m` 回退面板，其他尺度直接报错而不是静默降级。
- 北交所仅 `92xxxx` 新代码可用；`43/83` 开头的老代码新浪可能停更，服务会因「最新数据距请求日期过远」拒绝预测。
- `1m` 只有约 9 个交易日，KiT 的成交量 EMA 预热需要约 60 个交易日，因此首次 `1m` 预测会提示 warmup 不足。

## 6. API

- `POST /api/predict` `{symbol, scale, asof?, n_paths?, steps?, seed?}` → 摘要（分位数、上涨概率、回撤、波动、代表路径、`close_bands`、`context_tail`）
- `GET /api/predict/{id}` → 完整路径 npz（`paths [K,Lh,5]`、`pred_*`、`future_ts`、`prev_close`）
- `DELETE /api/predict/{id}`、`GET /api/cache/stats`
- `POST /api/jobs/batch` → 顺序批量任务；`GET /api/jobs/{id}` 查进度
- `GET /healthz`、`GET /api/meta`、`GET /api/search?q=`

缓存键覆盖窗口内全部 OHLCV 指纹 + 权重/统计 sha256 + 采样参数，同一请求并发时只推理一次（单飞锁）。

## 7. 校验

```bash
uv run pytest tests/ -q                 # 适配层 / 面板客户端 / HTTP 契约
uv run ruff check app tests scripts
KIT_GOLDEN=1 uv run pytest tests/test_golden.py -q   # 与上游 CLI 对拍（慢）
uv run python scripts/calibrate.py --case 300368.SZ,1d,2026-01-05
```

`calibrate.py` 用同一窗口、同一 seed/paths/steps，在**同一设备（默认 cpu）**上分别运行上游 `eval/infer_for_pred.py` 与本服务引擎，逐字段比较预测 OHLCV，超出容差即失败。

## 8. 写回（可选，默认关闭）

`WRITEBACK=true` 时，每次 `1d` 预测成功后向面板扩展表 `kit_forecast` 写入一行（`ret_5d/ret_10d/ret_20d/prob_up_20d/vol_20d/path_count`），日期为锚点日。需要：

1. 面板已建 `timeseries` 类型扩展表 `kit_forecast`，数值字段同名；
2. Token 勾选 `write:ext`；
3. 写回失败只产生 warning，不影响预测响应。

预测只使用锚点日及以前的数据，写回只落在锚点日，避免未来函数。

## 9. 许可

KiT 为 **AGPL-3.0**，本目录与其 `vendor/` 属独立模块。对外提供网络服务时需按 AGPL 提供对应源码；不要把 KiT 代码复制进面板仓库主体。权重与数据许可请遵循上游 Hugging Face 仓库说明。

## 10. 排错

| 现象 | 处理 |
| --- | --- |
| `401` Token 缺失或无效 | 配置 `PANEL_TOKEN` 并重启 |
| `403` scope 不足 | 为 Token 勾选 `read:market`（写回再勾 `write:ext`） |
| `422` 历史不足 / 停牌缺口 / 分钟不完整 | 换标的或换锚点日；检查新浪数据是否覆盖该标的与日期 |
| `422` 最新分钟数据距请求日期过远 | 新浪不覆盖该标的（如北交所老代码）或锚点早于可回溯范围 |
| `1m` 只有 9 个交易日 | 新浪单次上限 1970 根；这是数据源上限，不是配置问题 |
| `503` 模型未就绪 | 看服务日志：缺权重 / stats / vendor，或 checkpoint 窗口不匹配 |
| 嵌入页空白 | 面板 HTTPS 混合内容限制，见第 4 节 |
| 首次分钟预测成交量特征偏差 warning | 分钟历史不足 EMA 预热；服务会随每日运行积累本地结果 |
