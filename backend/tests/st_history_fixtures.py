"""Explicit fake plugin histories for tests of ordinary/ST market behavior."""
from datetime import date

import polars as pl


def write_st_events(root, states: dict[str, bool], *, day: date = date(1990, 1, 1)):
    path = root / "financials/st_name_changes/part.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    events = pl.DataFrame({
        "symbol": list(states), "change_date": [day] * len(states),
        "announce_date": [day] * len(states),
        "name": ["*ST历史样本" if value else "历史普通样本" for value in states.values()],
        "is_st": list(states.values()), "source": ["test:plugin"] * len(states),
    })
    events.write_parquet(path)
    return events
