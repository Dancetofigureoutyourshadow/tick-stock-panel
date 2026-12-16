# ELTDX 新闻资讯扩展

源码内扩展，提供：

- 市场要闻、财经/政策频道、84 个资讯频道；
- 最近时间窗内的重要新闻排名；
- 股票、行业/板块、宏观和主题定向查询；
- 行业/概念词表 + AI 翻译 + 白名单校验；
- 股票详情的个股新闻、研报、公告、所属行业新闻/研报；
- AI 大盘复盘和 AI 助手 `query_news` 工具。

## 依赖

```bash
cd backend
./.venv/bin/python -m pip install "eltdx>=3.3.5"
```

不需要 API Key。未安装时接口返回 503，前端显示不可用提示，不影响其他功能。

## 查询规则

- `brief`：全局重要性排名，默认 24 小时；政策/宏观/市场/行业/公司分层，结合来源权威、跨频道覆盖、首页位置、时效、内容质量。
- `query(scope=stock)`：个股新闻、研报、公告及所属行业背景，相关性优先。
- `query(scope=industry)`：先从本地 `ext_hy_ths`、`ext_gn_ths` 和 eltdx 板块名构建词表，再预筛候选；必要时调用 AI 将自然语言翻译为真实存在的行业/概念，AI 编造的名称会被丢弃。
- `query(scope=macro)`：宏观、时政、国内/国际财经频道，按增长、物价、政策、外部环境分类。
- 无 AI 或 AI 失败时退回本地关键词匹配，不阻断查询。

所有新闻结果带 `rank`、`final_score`、`score_breakdown` 和 `rank_reasons`，只用于资讯展示和 AI 检索，不进入回测数据。

## 路由

- `GET /api/custom/news/status`
- `GET /api/custom/news/channels`
- `GET /api/custom/news/home`
- `GET /api/custom/news/channel/{channel}`
- `GET /api/custom/news/policy`
- `GET /api/custom/news/brief`
- `POST /api/custom/news/query`
- `GET /api/custom/news/stock/{symbol}?kind=news|research|announcements|industry`
- `GET /api/custom/news/detail?detail_type=...&record_id=...&tableid=...`（按列表记录的命名空间懒加载正文）
- `GET /api/custom/news/recap`

## 前端

- 侧栏「资讯」→ `/news`：重要、政策、最新、频道，以及自然语言定向搜索。
- 个股详情 → 「新闻/公告」：个股新闻、研报、公司公告、所属行业新闻/研报。行业内容与个股内容分开标注。

## 限制

- 市场资讯是近期资讯流和分页，不是任意历史日期新闻库；历史复盘不注入当前新闻。
- 新闻正文按标题点击后懒加载；上游正文可能是 HTML 或纯文本，服务端会转成纯文本后返回，不将新闻写入 `ext_data` 或回测因子。
- 外部链接只允许 http/https；标题和正文均以纯文本展示。
- eltdx 使用非商业学习/研究许可；商业使用前需自行确认授权。
