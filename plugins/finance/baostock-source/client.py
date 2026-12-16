"""baostock SDK 薄封装：单例 login/logout，线程安全。"""
from __future__ import annotations

import threading

BAOSTOCK_FIELDS = "date,code,close,peTTM,pbMRQ,psTTM,pcfNcfTTM"


class BaoStockError(RuntimeError):
    pass


class Client:
    def __init__(self):
        self._lock = threading.Lock()
        self._bs = None

    def __enter__(self):
        import baostock as bs
        lg = bs.login()
        if str(lg.error_code) != "0":
            raise BaoStockError(f"baostock 登录失败: {lg.error_msg}")
        self._bs = bs
        return self

    def __exit__(self, *_args):
        if self._bs is not None:
            self._bs.logout()
            self._bs = None

    def valuation_rows(self, bs_symbol, start, end, fields=BAOSTOCK_FIELDS):
        with self._lock:
            rs = self._bs.query_history_k_data_plus(
                bs_symbol, fields, start_date=start, end_date=end,
                frequency="d", adjustflag="3",
            )
            out = []
            while str(rs.error_code) == "0" and rs.next():
                out.append(rs.get_row_data())
            return rs.fields, out
