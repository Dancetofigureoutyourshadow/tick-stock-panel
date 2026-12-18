# ELTDX + 腾讯双源分钟行情插件

这个插件把两套分钟 K 源合并为一个宿主数据源。股票和 ETF 按代码稳定分流到
ELTDX 或腾讯，指数固定使用腾讯，北交所固定使用 ELTDX。相同标的不会在两路重复请求。

两路各自最多 5 个 worker 和 5 个在途请求，两源合计最多 10 个；每个数据源各自使用
容量为 1、速率为 5 req/s 的令牌桶，避免某个源的等待占住另一个源的令牌。腾讯 HTTP 429
或可识别的限流异常每次等待 10 秒后继续重试；再次限流继续等待 10 秒。ELTDX 原生
客户端返回包含 429、rate limit 或 too many request 的异常时采用相同策略。

ELTDX 是可选的本机原生依赖。缺少 ELTDX 时插件仍可用，所有标的自动走腾讯；安装
ELTDX 后重启服务即可恢复双源分流。腾讯仍不提供北交所完整分钟 K，因此北交所不会
路由到腾讯。

插件只声明 `minute` / `1m` 能力，其他周期由面板本地聚合，正式分钟表和断点由宿主
负责维护。

## 构建

```bash
backend/.venv/bin/python plugins/minute/dual-minute-source/build_package.py \
  generated/dual-minute-0.1.2.zip
```

在「设置 → 导入与备份」导入 ZIP。插件升级在重启后生效，再将分钟能力切换到
「ELTDX + 腾讯分钟行情」。
