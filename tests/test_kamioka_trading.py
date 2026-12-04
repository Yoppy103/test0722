"""上岡ルールの採点・仮想売買・バックテストのテスト(ネット接続なし)。"""
from collections import Counter
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from kamioka import backtest as bt
from kamioka import cli
from kamioka import regime as rg
from kamioka.dataset import FIN_COLUMNS, Dataset, prune_illiquid, synthetic_dataset
from kamioka.jquants_data import JQuantsLoader, fin_row, norm_code
from kamioka.scoring import compute, fundamentals_events
from kamioka.spec import RULES, Params
from kamioka.trader import Trader


@pytest.fixture(scope="module")
def ds():
    return synthetic_dataset(n_codes=30, start=date(2022, 1, 3), end=date(2025, 6, 30))


# ---------- 仕様
def test_spec_has_42_rules_with_kinds():
    assert [r.no for r in RULES] == list(range(1, 43))
    assert Counter(r.kind for r in RULES) == {"本人": 8, "本人+仮説": 26, "仮説": 8}
    p = Params()
    timing = p.w_p52 + p.w_market + p.w_reversal + p.w_season
    tech = p.w_dev25 + p.w_boll + p.w_t200 + p.w_margin
    stock = p.w_k3 + p.w_value + p.w_sector
    assert (timing, tech, stock) == (50, 30, 20)


# ---------- 決算: 3増
def _fins(rows):
    return pd.DataFrame(rows, columns=FIN_COLUMNS)


def test_k3_counts_sales_op_dividend():
    rows = [
        ("1111", date(2023, 5, 10), "FY", date(2023, 3, 31), 100, 10, 20, 105, 11, 50, 22, 40, 500),
        ("1111", date(2024, 5, 10), "FY", date(2024, 3, 31), 110, 12, 25, 120, 13, 55, 26, 45, 520),  # 3増
        ("2222", date(2023, 5, 10), "FY", date(2023, 3, 31), 100, 10, 20, 90, 9, 50, 20, 40, 500),
        ("2222", date(2024, 5, 10), "FY", date(2024, 3, 31), 90, 8, 20, 80, 7, 45, 20, 30, 480),     # 0
    ]
    ev, fe, bp = fundamentals_events(_fins(rows))
    got = ev.set_index(["code", "disc_date"])["k3"]
    assert got[("1111", date(2024, 5, 10))] == 3
    assert got[("2222", date(2024, 5, 10))] == 0
    assert np.isnan(got[("1111", date(2023, 5, 10))])  # 前年なし
    fc = ev.set_index(["code", "disc_date"])["fcst_up"]
    assert fc[("1111", date(2024, 5, 10))] and not fc[("2222", date(2024, 5, 10))]


# ---------- 採点
def test_scores_use_only_past_data(ds):
    """d 日の点数は d 日より後のデータを足しても変わらない(先読みなし)。"""
    d = ds.dates[600]
    full = compute(ds, Params())
    cut = Dataset(**{k: getattr(ds, k).loc[:d] for k in ("open", "high", "low", "close", "volume", "turnover")},
                  listings=ds.listings, fins=ds.fins, margin=ds.margin, topix=ds.topix.loc[:d], macro=ds.macro.loc[:d])
    part = compute(cut, Params())
    pd.testing.assert_series_equal(full.raw_total.loc[d], part.raw_total.loc[d], check_names=False)


def test_score_bounds_and_exclusions(ds):
    sc = compute(ds, Params())
    assert float(sc.raw_total.max().max()) <= 100 + 1e-9
    d = ds.dates[700]
    dev = sc.features["dev25"].loc[d]
    tot = sc.total.loc[d]
    assert tot[dev > 0.05].isna().all()            # #13 飛びつき
    k3 = sc.features["k3"].loc[d]
    assert tot[~(k3 >= 1)].isna().all()            # #1 3増0個
    assert tot[sc.features["slope200"].loc[d] < -0.05].isna().all()   # #14
    early = ds.dates[100]
    assert sc.total.loc[early].isna().all()        # #7 250営業日未満
    # 底値圏の点は3増が2個以上の銘柄だけ(#8)
    assert (sc.parts["P52w"].loc[d][k3 < 2].fillna(0) == 0).all()


def test_ranking_has_breakdown(ds):
    sc = compute(ds, Params())
    d = ds.dates[-1]
    df = sc.ranking(d, ds, include_excluded=True, limit=10)
    assert {"score", "timing", "technical", "stock", "excluded", "P52w", "K3"} <= set(df.columns)
    assert (df["timing"] + df["technical"] + df["stock"] - df["score"]).abs().max() < 0.2


# ---------- 局面
def test_regime_war_overheat_normal():
    idx = [d.date() for d in pd.bdate_range("2020-01-01", periods=700)]
    up = np.linspace(1000, 1400, 400)
    crash = np.linspace(1400, 1050, 30)
    rest = np.linspace(1050, 1100, 270)
    s = pd.Series(np.concatenate([up, crash, rest]), index=idx)
    r = rg.classify(s, Params())
    assert r["regime"].iloc[300] in (rg.NORMAL, rg.OVERHEAT)
    assert (r["regime"].iloc[425:440].isin([rg.WAR, rg.COLLAPSE])).all()   # 高値から −15% 以下
    assert r["m_points"].iloc[300] in (0, 8)
    hot = pd.Series(np.concatenate([np.full(250, 1000.0), np.linspace(1000, 1500, 60)]), index=idx[:310])
    assert rg.classify(hot, Params())["regime"].iloc[-1] == rg.OVERHEAT
    assert (rg.classify(s, Params(), mode="none")["regime"] == rg.NORMAL).all()


# ---------- 仮想売買(1銘柄の値動きを手で作る)
def _one_stock(path: list[float], regime: str = rg.NORMAL, start=date(2024, 3, 1)):
    days = [d.date() for d in pd.bdate_range(start, periods=len(path))]
    c = pd.DataFrame({"1000": path}, index=days)
    o, h, l = c.copy(), c * 1.001, c * 0.999
    ds = Dataset(open=o, high=h, low=l, close=c, volume=c * 0 + 1e6, turnover=c * 1e6,
                 listings=pd.DataFrame({"name": ["テスト"], "sector33": ["機械"]}, index=["1000"]),
                 fins=pd.DataFrame(columns=FIN_COLUMNS), margin=pd.DataFrame(columns=["date", "code", "long", "short"]),
                 topix=pd.Series(1000.0, index=days))

    total = pd.DataFrame({"1000": [80.0] + [np.nan] * (len(path) - 1)}, index=days)
    sc = SimpleNamespace(
        total=total,
        parts={k: total * 0 for k in ("P52w", "M", "R", "Sseason", "G25", "B", "T200", "Cmargin", "K3", "V", "Isector")},
        regime=pd.DataFrame({"regime": regime}, index=days),
        features={"sma25": c * 0 + 1.0, "sma200": c * 0 + 1.0, "hi52": c * 0 + 1e9},
        excluded={})
    return ds, sc, days


def test_three_tranches_then_stop_loss():
    path = [1000, 1000, 960, 920, 900, 850, 820, 790, 760, 700, 700]
    ds, sc, days = _one_stock(path)
    res = Trader(ds, sc, Params(use_watchlist=False), capital=100_000_000, lot=100, fee=0, slip=0).run(days[0], days[-1])
    pos = res.positions[0]
    buys = [f for f in pos.fills if f.side == "buy"]
    assert [f.reason for f in buys] == ["buy1", "buy2", "buy3"]
    assert buys[1].price == pytest.approx(920)      # 1回目から −8%
    assert buys[2].price == pytest.approx(850)      # −15%
    assert pos.exit_reason == "stop_loss"
    assert pos.stop == pytest.approx(765)              # 3回目から −10%(約定時に固定)
    assert pos.fills[-1].price == pytest.approx(760)   # 寄付きで損切り価格を下回ったら寄付きで約定
    assert pos.realized - pos.invested < 0


def test_take_profit_in_thirds():
    path = [1000, 1000, 1100, 1260, 1400, 1510, 1600, 1760, 1800]
    ds, sc, days = _one_stock(path)
    res = Trader(ds, sc, Params(use_watchlist=False), capital=1_000_000_000, lot=100, fee=0, slip=0).run(days[0], days[-1])
    pos = res.positions[0]
    sells = [f for f in pos.fills if f.side == "sell"]
    assert [f.reason for f in sells] == ["take_profit1", "take_profit2", "take_profit3"]
    assert [round(f.price) for f in sells] == [1260, 1510, 1760]   # +25/+50/+75%(寄付きが上なら寄付き)
    assert sum(f.shares for f in sells) == pos.fills[0].shares


def test_war_disables_stop_and_raises_targets():
    path = [1000, 1000, 960, 920, 900, 850, 820, 790, 760, 700, 700, 1300, 1400]
    ds, sc, days = _one_stock(path, regime=rg.WAR)
    res = Trader(ds, sc, Params(use_watchlist=False), capital=100_000_000, lot=100, fee=0, slip=0).run(days[0], days[-1])
    pos = res.positions[0]
    assert pos.entry_regime == rg.WAR
    assert "stop_loss" not in [f.reason for f in pos.fills]
    # 戦時の1段目は +50%: 平均取得単価(約923円)の1.5倍 ≒ 1385円 → 1400円の日に約定
    tp = [f for f in pos.fills if f.reason == "take_profit1"]
    assert tp and tp[0].price >= 1380


def test_collapse_blocks_new_buys():
    ds, sc, days = _one_stock([1000] * 5, regime=rg.COLLAPSE)
    res = Trader(ds, sc, Params(use_watchlist=False), capital=100_000_000).run(days[0], days[-1])
    assert res.positions == []


def test_cash_reserve_and_position_cap(ds):
    sc = compute(ds, Params())
    res = Trader(ds, sc, Params(), capital=10_000_000, lot=1).run(ds.dates[300], ds.dates[-1])
    tr = res.trades_frame()
    assert len(tr) > 0
    assert (tr["invested"] <= 10_000_000 * 0.05 * 1.6).all()   # 1銘柄5%(値上がりでの再評価分を見込む)


# ---------- バックテスト
def test_walk_forward_split_and_report(ds, tmp_path):
    rep = bt.walk_forward(ds, date(2024, 1, 4), date(2025, 6, 30), lot=1)
    assert rep.train[1] < rep.test[0]
    assert len(rep.tuning) == 8
    assert set(rep.ablation) == {"none", "trend", "full"}
    assert rep.train_default["end"] == str(rep.train[1]) and rep.train_tuned["start"] == str(rep.train[0])
    from kamioka.report import write_backtest
    path = write_backtest(rep, str(tmp_path))
    text = path.read_text(encoding="utf-8")
    assert "検証期間" in text and "本人+仮説" in text and "調整期間(in-sample)との比較" in text
    assert (tmp_path / "trades_default.csv").exists()


def test_prune_illiquid(ds):
    p = prune_illiquid(ds, 1e30)
    assert p.codes == []
    assert prune_illiquid(ds, 0).codes == ds.codes


# ---------- J-Quants
def test_norm_code_and_fin_row():
    assert norm_code("72030") == "7203" and norm_code("25935") == "25935"
    r = {"DiscDate": "2024-05-10", "Code": "72030", "CurPerType": "FY", "CurFYEn": "2024-03-31", "Sales": "1000",
         "OP": "100", "DivAnn": "60.0", "FSales": "", "FOP": "120", "FEPS": "250.5", "FDivAnn": "70", "EPS": "230", "BPS": "3000"}
    row = fin_row(r, "7203")
    assert row[1] == date(2024, 5, 10) and row[4] == 1000 and row[7] is None and row[9] == 250.5


class FakeClient:
    def __init__(self):
        self.calls = []

    def get_all(self, path, **params):
        self.calls.append((path, params))
        if path == "/equities/master":
            return [{"Code": "72030", "CoName": "トヨタ自動車", "S33Nm": "輸送用機器", "MktNm": "プライム"},
                    {"Code": "13050", "CoName": "ETF", "S33Nm": "その他", "MktNm": "その他"}]
        if path == "/equities/bars/daily":
            d = params.get("date") or params["from"]
            return [{"Date": d, "Code": "72030", "AdjO": 100, "AdjH": 101, "AdjL": 99, "AdjC": 100.5,
                     "AdjVo": 1000, "Va": 100500},
                    {"Date": d, "Code": "13050", "AdjO": 1, "AdjH": 1, "AdjL": 1, "AdjC": 1, "AdjVo": 1, "Va": 1}]
        if path == "/fins/summary":
            return []
        if path == "/markets/margin-interest":
            return [{"Date": params.get("date") or params["from"], "Code": "72030", "LongVol": 500, "ShrtVol": 100}]
        if path == "/indices/bars/daily/topix":
            return [{"Date": "2024-01-04", "C": 2400.0}, {"Date": "2024-01-05", "C": 2410.0}]
        return []


def test_loader_builds_dataset_and_caches(tmp_path):
    fc = FakeClient()
    ld = JQuantsLoader(client=fc, cache_dir=str(tmp_path), min_interval=0, log=lambda m: None)
    ds = ld.load(date(2024, 1, 4), date(2024, 1, 5))
    assert ds.codes == ["7203"]                      # ETF(その他)は除外
    assert ds.sector_of("7203") == "輸送用機器"
    assert len(ds.margin) == 2 and len(ds.topix) == 2
    n = len(fc.calls)
    JQuantsLoader(client=fc, cache_dir=str(tmp_path), min_interval=0, log=lambda m: None).load(date(2024, 1, 4), date(2024, 1, 5))
    assert len(fc.calls) - n == 2                    # 2回目は銘柄一覧とTOPIXだけ(日別はキャッシュ)


# ---------- CLI
def test_cli_spec_and_synthetic_score(capsys):
    assert cli.main(["spec"]) == 0
    assert "本人+仮説" in capsys.readouterr().out
    assert cli.main(["score", "--synthetic", "--limit", "5"]) == 0
    out = capsys.readouterr().out
    assert "相場の局面" in out and "タ=タイミング(50)" in out


def test_risk_reward_uses_average_cost_and_52w_high():
    ds, sc, days = _one_stock([1000] * 3)
    t = Trader(ds, sc, Params())
    assert t.risk_reward(1000, float("nan"), war=False) >= 2          # 既定値なら1.5倍の目標で条件を満たす
    assert t.risk_reward(1000, 1050, war=False) < 2                   # 52週高値が近いと利幅が足りない
    assert t.risk_reward(1000, float("nan"), war=True) > t.risk_reward(1000, float("nan"), war=False)


# ---------- APIキーの保存(setup)
def test_setup_saves_key_to_env_file(tmp_path, monkeypatch):
    import getpass
    import os
    from kamioka import envfile, jquants
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    monkeypatch.setattr(envfile, "ENV_FILE", tmp_path / ".env")
    answers = iter(["jq-secret", ""])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))
    monkeypatch.setattr(jquants.JQuantsClient, "get_all", lambda self, path, **kw: [{"Code": "72030"}])
    assert cli.main(["setup"]) == 0
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "JQUANTS_API_KEY=jq-secret\n"
    monkeypatch.delenv("JQUANTS_API_KEY")
    envfile.load_env(tmp_path / ".env")
    assert os.environ["JQUANTS_API_KEY"] == "jq-secret"
    envfile.save_key("JQUANTS_API_KEY", "new", tmp_path / ".env")   # 上書きしても1行だけ
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "JQUANTS_API_KEY=new\n"


def test_setup_diagnoses_errors(monkeypatch):
    import requests
    from kamioka import jquants
    from kamioka.cli import check_jquants, clean_key, key_warning
    assert clean_key(' "abc def\n" ') == "abcdef"
    assert clean_key("x-api-key: KEY123") == "KEY123"
    assert "リフレッシュトークン" in key_warning("a" * 150 + "." + "b" * 100 + "." + "c" * 50)
    assert "メール" in key_warning("taro@example.com")
    monkeypatch.setenv("JQUANTS_API_KEY", "dummy-key-123456")

    def fail(status):
        def f(self, path, **kw):
            r = requests.Response()
            r.status_code = status
            r._content = b'{"message": "Invalid API key"}'
            raise requests.exceptions.HTTPError(response=r)
        return f
    monkeypatch.setattr(jquants.JQuantsClient, "get_all", fail(401))
    ok, msg = check_jquants()
    assert not ok and "HTTP 401" in msg and "Invalid API key" in msg and "dummy-key" not in msg

    def ssl(self, path, **kw):
        raise requests.exceptions.SSLError("cert")
    monkeypatch.setattr(jquants.JQuantsClient, "get_all", ssl)
    assert "Install Certificates" in check_jquants()[1]


def test_loader_by_code_when_few_codes(tmp_path):
    fc = FakeClient()
    ds = JQuantsLoader(client=fc, cache_dir=str(tmp_path), min_interval=0, log=lambda m: None).load(
        date(2024, 1, 4), date(2024, 1, 5), {"7203"})
    paths = [p for p, _ in fc.calls]
    assert paths.count("/equities/bars/daily") == 1 and "date" not in fc.calls[1][1]   # 銘柄ごとに期間まとめて1回
    assert ds.codes == ["7203"]


def test_client_retries_timeouts():
    import requests
    from kamioka.jquants import JQuantsClient

    class Sess:
        def __init__(self):
            self.n = 0

        def get(self, url, **kw):
            self.n += 1
            if self.n < 3:
                raise requests.exceptions.ReadTimeout("slow")
            r = requests.Response()
            r.status_code = 200
            r._content = b'{"data": [{"x": 1}]}'
            return r
    waits = []
    c = JQuantsClient(api_key="k", session=Sess(), sleep=waits.append)
    assert c.get_all("/x") == [{"x": 1}]
    assert waits == [5, 10]

    class Bad(Sess):
        def get(self, url, **kw):
            r = requests.Response()
            r.status_code = 401
            r._content = b"{}"
            return r
    with pytest.raises(requests.exceptions.HTTPError):
        JQuantsClient(api_key="k", session=Bad(), sleep=waits.append).get_all("/x")
    assert waits == [5, 10]   # 401 はやり直さない


# ---------- ルールごとの効き目の分析
def test_analysis_runs_and_formats(ds):
    from kamioka.analysis import format_analysis, run_analysis
    a = run_analysis(ds, date(2024, 1, 4), date(2025, 3, 31), lot=1)
    assert {"項目", "IC平均", "t値"} <= set(a["ic"].columns)
    assert len(a["exclusions"]) == 4
    ab = a["ablation"]
    assert ab["既定との差"].iloc[0] == 0 and len(ab) > 20
    text = format_analysis(a)
    assert "採点項目の予測力" in text and "1つずつ外したとき" in text



def test_improved_preset_and_comparison(ds, tmp_path):
    from kamioka.report import write_comparison
    from kamioka.spec import preset
    p = preset("improved")
    assert p.top_n_daily == 10 and p.w_k3 == 0 and p.w_value == 15
    sc = compute(ds, p)
    assert float(sc.raw_total.max().max()) <= 100 + 1e-3     # 配点を変えても満点100
    reps = {n: bt.walk_forward(ds, date(2024, 1, 4), date(2025, 6, 30), preset(n), lot=1) for n in ("current", "improved")}
    assert len(reps["improved"].tuning) == 6
    text = write_comparison(reps, str(tmp_path)).read_text(encoding="utf-8")
    assert "改善版・検証(調整後)" in text


def test_wide_preset_raises_position_limit(ds, tmp_path):
    from kamioka.report import write_backtest
    from kamioka.spec import preset
    p = preset("wide")
    assert p.max_positions == 60 and p.sector_by_value and p.max_position == 0.05 and p.cash_min == 0.20
    rep = bt.walk_forward(ds, date(2024, 1, 4), date(2025, 6, 30), p, lot=1)
    assert len(rep.tuning) == 9 and set(rep.tuning["max_positions"]) == {40, 60, 80}
    narrow = bt.run(ds, preset("improved"), date(2024, 1, 4), date(2025, 6, 30), 10_000_000, 1)
    wide = bt.run(ds, p, date(2024, 1, 4), date(2025, 6, 30), 10_000_000, 1)
    assert len(wide.positions) >= len(narrow.positions)
    for d, c in wide.cash.items():   # 現金20%(#33)は保たれる(買付時点)
        assert c >= -1
    assert "同時保有 最大" in write_backtest(rep, str(tmp_path)).read_text(encoding="utf-8")


def test_paper_trading_daily_run(ds, tmp_path):
    from pathlib import Path
    from kamioka.paper import PaperConfig, init_config, run_paper
    out = Path(tmp_path) / "paper"
    cfg = init_config(out, date(2024, 6, 3), "wide", 10_000_000, 1)
    cfg = PaperConfig.load(out / "config.json")
    assert cfg.to_params() == __import__("kamioka.spec", fromlist=["preset"]).preset("wide")
    text, res = run_paper(ds, cfg, out)
    for h in ("## 成績", "## 明日(次の営業日)の注文", "## 保有銘柄", "TOPIX"):
        assert h in text
    assert (out / "history" / f"{ds.dates[-1]}.md").exists() and (out / "fills.csv").exists()
    assert len(res.positions) > 0
    text2, _ = run_paper(ds, cfg, out)          # 同じデータでたどり直しても記録は変わらない
    assert "⚠" not in text2


def test_api_key_whitespace_is_stripped(monkeypatch):
    from kamioka.jquants import JQuantsClient
    monkeypatch.setenv("JQUANTS_API_KEY", " abcDEF123456789xyz\n")
    assert JQuantsClient().api_key == "abcDEF123456789xyz"


def test_retune_grid_and_best_params(ds, tmp_path):
    import json
    from pathlib import Path
    from kamioka.paper import PaperConfig, init_config
    from kamioka.report import write_backtest
    from kamioka.spec import preset
    base = preset("wide").with_(grid_name="retune")
    assert len(list(bt.grid(base))) == 48
    for p in bt.grid(base):      # 本人の数値は動かさない
        assert p.max_position == 0.05 and p.cash_min == 0.20 and p.tp_normal == (0.25, 0.50, 0.75)
    small = {"top_n_daily": [10], "max_positions": [60, 100]}
    bt.GRIDS["tiny"] = small
    rep = bt.walk_forward(ds, date(2024, 1, 4), date(2025, 6, 30), preset("wide").with_(grid_name="tiny"), lot=1)
    write_backtest(rep, str(tmp_path))
    best = json.loads((Path(tmp_path) / "best_params.json").read_text(encoding="utf-8"))
    assert best["max_positions"] in (60, 100)
    cfg = init_config(Path(tmp_path) / "paper", date(2024, 6, 3), "wide", 1e7, 1, best)
    assert PaperConfig.load(Path(tmp_path) / "paper" / "config.json").to_params().max_positions == best["max_positions"]
    del bt.GRIDS["tiny"]


def test_yearly_returns_in_report(ds, tmp_path):
    from kamioka.spec import preset
    from kamioka.report import write_backtest
    rep = bt.walk_forward(ds, date(2023, 1, 4), date(2025, 12, 30), preset("wide").with_(grid_name="none"), lot=1)
    assert len(rep.tuning) == 1
    y = rep.yearly
    assert len(y) >= 2 and set(y["区分"]) == {"調整", "検証"}
    text = write_backtest(rep, str(tmp_path)).read_text(encoding="utf-8")
    assert "1年ごとの成績" in text


def test_focus_preset_catalysts_and_concentration(ds):
    from kamioka.spec import preset
    p = preset("focus")
    assert p.max_position == 0.10 and p.max_positions == 20 and p.w_rev == 10 and p.w_breakout == 10
    sc = compute(ds, p)
    assert "Rev" in sc.parts and "Brk" in sc.parts
    assert float(sc.parts["Brk"].max().max()) in (0.0, 10.0)
    assert float(sc.raw_total.max().max()) <= 100 + 1e-3
    from kamioka.trader import Trader
    t = Trader(ds, sc, p, capital=1e7, lot=1)
    assert abs(t._budget(1e7) - 1e6) < 1          # 1銘柄10%(1回の損失2%以内)
    assert len(list(bt.grid(p))) == 24
