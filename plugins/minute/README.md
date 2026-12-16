# 分钟数据源插件

`minute` 能力（分时图与分钟回测）的数据源源码包。当前只有一个包，
它把 1 分钟 K 换到免 Key 的腾讯公开接口。以下命令在仓库根目录执行。

| 子目录 | 能力 | 说明 |
| --- | --- | --- |
| [`tencent-minute-source/`](./tencent-minute-source/README.md) | `minute`（仅 `freq="1m"`） | 腾讯 1 分钟 K，成交量为手、成交额为元、时间为北京时间墙钟；成交额由分时累计值差分补充 |

## 这一类为什么单独成目录

分钟是本项目里唯一按**历史深度**分档的能力：默认来源 `tickflow` 是深历史，
插件源是浅历史。Provider 可用可选类属性声明深度（本包为 `minute_history_days = 22` 个交易日），
宿主在能力矩阵 `/api/settings/capability-matrix` 里透出该值，前端分时档位与默认窗口据此收窄
（实现见 `backend/app/api/settings.py` 的 `_minute_history_days()`）。
因此换分钟源前，先确认目标窗口能被浅源覆盖。

## 能力边界

- 只声明 `minute`，且 `freq != "1m"` 直接报错：5m/15m/30m/1h 等由调用方聚合，插件不提供多周期端点。
- **不声明 `full_minute`**（盘中全市场当日分钟落盘，路由字段 `full_minute_data_provider`）：
  该能力要求插件实现 `get_intraday_batch`（可选 `get_intraday_latest`），本包没有，
  因此不能接管「全量分钟」。有测试断言 `provider_has_dataset("tencent_minute", "full_minute")` 为 False。
- 不影响日 K、除权因子、实时快照、五档和财务路由；`depth5` 等失败也不跨源回退。
- 北交所暂无完整分钟 K：跳过并记录提示，不伪造 OHLC。
- 清单没有 `check: provider:availability`：无 Key、无本地凭据，就绪与否由宿主能力检测和试拉结果判定。

## 打包与启用

```bash
backend/.venv/bin/python plugins/minute/tencent-minute-source/build_package.py generated/tencent-minute-1.1.0.zip
```

构建脚本只打包根级清单与源码、说明，不包含缓存和测试。
导入「设置 → 导入与备份」→ 插件详情「试拉」（返回 0 条不算通过）→ 勾选分钟能力接管。
安装本身不切换路由；生效源见 `minute_data_provider`。

## 验证

```bash
PYTHONPATH=backend backend/.venv/bin/python -m pytest plugins/minute/tencent-minute-source/tests -q
backend/.venv/bin/ruff check plugins/minute
```

2026-11-20 实测：53 项离线插件测试通过，ruff 无告警。除原有数据口径、安装和路由契约外，
覆盖三路同日并发、取消与 429 停发、完整历史日跳过、缺根补拉、当天刷新、重启续拉与宿主流式落盘。

真实接口对照（3 只标的 × 2 个交易日）各 9 次请求，均返回 1,446 根且全部字段一致。
0.2 秒共享节流保持不变；该低延迟样本没有明显提速，续拉可以减少完整历史日的重复请求。

完整口径、限速参数与实测数据见 [子包 README](./tencent-minute-source/README.md)。

## 与其他分钟来源的区别

`plugins/web/kit-service/` 自带新浪 1m 客户端供 KiT 预测使用，属于服务内部实现，
不经过面板能力路由，也不受本目录插件的生效源影响。

包格式与 Provider 契约见
[../../docs/external-data-source-packages.md](../../docs/external-data-source-packages.md)、
[../../docs/plugin-development.md](../../docs/plugin-development.md)。
