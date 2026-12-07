"""サプライチェーン連動(kamioka.supply)のテスト(ネット接続なし)。"""
from datetime import date

import numpy as np
import pandas as pd
import pytest

from kamioka import backtest as bt
from kamioka import supply
from kamioka.dataset import FIN_COLUMNS, synthetic_dataset
from kamioka.scoring import compute
from kamioka.spec import Params, preset


@pytest.fixture(scope="module")
def ds():
    d = synthetic_dataset(n_codes=24, start=date(2022, 1, 3), end=date(2024, 12, 30))
    cust, sup1, sup2 = d.codes[0], d.codes[1], d.codes[2]
    d.supply_rel = pd.DataFrame({"supplier_code": [sup1, sup2, sup1], "supplier_name": ["A", "B", "A"],
                                 "customer": [cust, cust, "NVDA"], "customer_name": ["C", "C", "N"],
                                 "weight": [1.0, 0.5, 1.0], "note": ["", "", ""]})
    # 海外: 2023-06-01(現地)に NVDA が指数より +10% 上がった
    idx = pd.bdate_range("2022-01-03", "2024-12-30").date
    nv = pd.Series(100.0, index=idx)
    nv[nv.index >= date(2023, 6, 1)] = 110.0
    d.foreign_close = pd.DataFrame({"NVDA": nv, "^GSPC": 4000.0})
    return d


def test_relations_file_loads():
    rel = supply.load_relations()
    assert len(rel) > 50 and rel["supplier_code"].str.len().eq(4).all()
    assert set(rel["weight"]) <= {0.5, 1.0}
    assert "TSM" in supply.foreign_tickers(rel) and "^GSPC" in supply.foreign_tickers(rel)


def test_foreign_trigger_is_used_from_next_tokyo_day(ds):
    trig = supply.foreign_triggers(ds, ds.supply_rel, ds.foreign_close, 0.05)
    assert list(trig["customer"]) == ["NVDA"]
    assert trig["eff"].iloc[0] == date(2023, 6, 2)   # 現地 6/1 の終値は東京 6/2 の引けまでに分かる


def test_domestic_upward_revision_and_earnings_reaction():
    d = synthetic_dataset(n_codes=4, start=date(2023, 1, 2), end=date(2023, 12, 29))
    cust = d.codes[0]
    d.supply_rel = pd.DataFrame({"supplier_code": [d.codes[1]], "customer": [cust], "weight": [1.0]})
    d.fins = pd.DataFrame([
        (cust, date(2023, 5, 10), "FY", date(2024, 3, 31), 100, 10, 1, 110, 10.0, 1, 1, 1, 1),
        (cust, date(2023, 8, 9), "1Q", date(2024, 3, 31), 30, 3, None, 110, 11.0, 1, 1, 1, 1),  # 営業利益予想 +10%
    ], columns=FIN_COLUMNS)
    # 8/10 に顧客の株価が +8%(TOPIX は横ばい扱いでも十分)
    c = d.close[cust].copy()
    i = d.close.index.get_loc(date(2023, 8, 10))
    c.iloc[i:] *= 1.08
    d.close[cust] = c
    trig = supply.domestic_triggers(d, d.supply_rel, rev_min=0.05, earn_jump=0.03)
    kinds = dict(zip(trig["kind"], trig["eff"]))
    assert kinds.get("rev") == date(2023, 8, 10)     # 開示の翌営業日から
    assert kinds.get("earn") == date(2023, 8, 10)    # 翌営業日の反応を確かめた日
    ev = supply.supplier_events(d, Params(w_supply=10))
    assert set(ev["supplier"]) == {d.codes[1]}


def test_panel_window_and_weight(ds):
    ev = pd.DataFrame({"eff": [ds.dates[10], ds.dates[12]], "supplier": [ds.codes[2], ds.codes[2]],
                       "customer": ["x", "y"], "kind": ["jump", "jump"], "value": [0.1, 0.1], "weight": [0.5, 1.0]})
    pn = supply.panel(ev, ds.dates, ds.codes, days=5)
    col = pn[ds.codes[2]]
    assert col.iloc[9] == 0 and col.iloc[10] == 0.5 and col.iloc[12] == 1.0 and col.iloc[16] == 1.0 and col.iloc[17] == 0
    assert pn.drop(columns=ds.codes[2]).to_numpy().sum() == 0


def test_scoring_adds_supply_points_only_when_enabled(ds):
    off = compute(ds, preset("wide"))
    on = compute(ds, preset("supply"))
    assert off.parts["Sc"].to_numpy().sum() == 0
    sc = on.parts["Sc"]
    assert sc[ds.codes[1]].max() == 10 and sc[ds.codes[3]].max() == 0
    assert sc.at[date(2023, 6, 2), ds.codes[1]] == 10


def test_event_study_and_report(ds, tmp_path):
    p = preset("supply")
    (tr0, tr1), (te0, te1) = bt.split_dates(ds, date(2023, 1, 2), date(2024, 12, 30), 2 / 3)
    path = supply.write_study(ds, p, tmp_path, (tr0, tr1), (te0, te1), tradable=compute(ds, p).total.notna())
    text = path.read_text(encoding="utf-8")
    assert "イベント・スタディ" in text and "上乗せ" in text
    es = pd.read_csv(tmp_path / "supply_event_returns.csv")
    assert len(es) >= 1 and "1か月" in es


def test_walk_forward_supply_grid_runs(ds):
    base = preset("supply").with_(grid_name="none")
    rep = bt.walk_forward(ds, date(2023, 1, 2), date(2024, 12, 30), base, lot=1)
    assert "w_supply" in rep.tuning.columns
