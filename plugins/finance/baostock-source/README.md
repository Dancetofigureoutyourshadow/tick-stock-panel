# baostock 历史财务与估值数据源插件

免费、无需账号，提供 2005 年起的 A 股日频估值（peTTM/pbMRQ/pcfNcfTTM）与季度财务数据。

## 用途
补齐 `data/ext_data/valuation_hist` 的 2005-2019 段（现有聚宽因子库仅 2020 起）。
2020 重叠期实测：PE/PB 与聚宽因子库零差异；PCF 现金流口径不同需单独标注。

## 安装
在项目根目录执行：

```bash
uv pip install --python backend/.venv/bin/python -r plugins/finance/baostock-source/requirements.txt
backend/.venv/bin/python plugins/finance/baostock-source/build_package.py generated/baostock-source-1.0.2.zip
```
在「设置 → 导入与备份」导入 ZIP。已有旧版本时，重启后端以应用升级。
依赖清单位于 ZIP 根目录，迁移或重建后端虚拟环境后应重新安装。

## 接口
- `fetch_valuations(symbols, start, end)` → 日频估值 DataFrame（symbol/date/pe_ttm/pb_mrq/pcf_ncf_ttm）
- `get_financials(table, symbols)` → 宿主标准财务接口
- `test_dataset('financial', symbols)` → 试拉 2005 年估值

## 边界
- baostock 单线程，全市场补数较慢；建议按标的/年份增量
- 不写用户账户信息，不依赖 app.* 模块
