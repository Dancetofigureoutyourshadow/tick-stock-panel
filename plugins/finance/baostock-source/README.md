# baostock 历史财务与估值数据源插件

免费、无需账号，提供 2005 年起的 A 股日频估值（peTTM/pbMRQ/pcfNcfTTM）与季度财务数据。

## 用途
补齐 `data/ext_data/valuation_hist` 的 2005-2019 段（现有聚宽因子库仅 2020 起）。
2020 重叠期实测：PE/PB 与聚宽因子库零差异；PCF 现金流口径不同需单独标注。

## 安装
```bash
cd backend && ./.venv/bin/python -m pip install baostock
```
然后在数据源管理页安装本插件 zip。

## 接口
- `fetch_valuations(symbols, start, end)` → 日频估值 DataFrame（symbol/date/pe_ttm/pb_mrq/pcf_ncf_ttm）
- `get_financials(table, symbols)` → 宿主标准财务接口
- `test_dataset('financial', symbols)` → 试拉 2005 年估值

## 边界
- baostock 单线程，全市场补数较慢；建议按标的/年份增量
- 不写用户账户信息，不依赖 app.* 模块
