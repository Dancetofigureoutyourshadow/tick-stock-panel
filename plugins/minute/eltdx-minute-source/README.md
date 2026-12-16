# ELTDX 1 分钟行情外部数据源插件

插件仅声明 `minute` 能力并只提供 `freq="1m"`，不改宿主日 K、快照、五档和
全量分钟路由。

## 数据口径

- 使用 `eltdx.TdxClient` 直连通达信行情主站。
- 支持沪深股票、北交所股票和场内 ETF；指数分钟明确返回空。
- 输出 `symbol/datetime/open/high/low/close/volume/amount`，时间为北京时间墙钟。
- 成交量单位为手、成交额单位为元，价格为原始价。
- 实测分钟历史约 90～100 个交易日，声明 `minute_history_days = 90`。
- 09:30 集合竞价量并入 09:31；不从时间标签推断分钟是否已经闭合。

## 安装

先在 backend 虚拟环境安装 `eltdx>=3.3.5`，再执行：

```bash
backend/.venv/bin/python plugins/minute/eltdx-minute-source/build_package.py \
  generated/eltdx-minute-0.1.2.zip
```

安装 ZIP 后由用户显式选择分钟数据源；安装本身不切换路由。

## 边界

- 不声明 `full_minute`，全量分钟仍走 TickFlow。
- 非 `1m`、非法代码或反向时间窗在网络请求前失败。
- 单标的取数失败抛 `ProviderRequestError`，不伪装成合法空数据。
- `iter_minute` 分批输出，供宿主逐帧落盘。
- 源时间标签的文字语义与闭合证据此前未获证实，因此时间契约显式标为未知，
  不能据此宣称分钟同步完成。

## 验证

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest \
  plugins/minute/eltdx-minute-source/tests -q
```
