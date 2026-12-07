"""ルールごとの効き目の分析(どのルールが効き、どれが足を引っ張っているか)。

3つの見方で測る:
  1. 採点項目の予測力: 各項目の点数と、その後60営業日の「全銘柄平均に対する超過リターン」の順位相関(IC)。
     IC がプラスなら点が高い銘柄ほど上がっている(効いている)。マイナスなら逆効果。
  2. 除外条件の妥当性: 除外された銘柄が、通過した銘柄よりその後上がっていたら、その除外は良い銘柄を捨てている。
  3. 売買ルールの寄与: 既定の設定から1つずつ外したり変えたりして全期間を仮想売買し、TOPIX超過リターンの差を見る。

市場全体で同じ値になる項目(相場の局面・季節性)は銘柄間の相関が測れないので、局面・月ごとのTOPIXのその後の動きで見る。
"""
from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import date

import numpy as np
import pandas as pd

from . import backtest as bt
from . import regime as rg
from . import scoring
from .dataset import Dataset
from .scoring import COMPONENTS, EXCLUSIONS, Scores
from .spec import Params
from .trader import Trader

LABELS = {"P52w": "底値圏 #8#11", "M": "相場の局面 #37-41", "R": "反転の兆し #12", "Sseason": "季節性 #18",
          "G25": "25日線乖離 #13", "B": "ボリンジャー #10", "T200": "200日線の向き #14", "Cmargin": "信用倍率 #17",
          "K3": "3増 #1", "V": "割安 #2", "Isector": "業種の強さ #5", "Rev": "上方修正 [仮説]", "Brk": "うねり転換 [仮説]",
          "Sc": "取引先の好材料 [仮説]"}
CROSS_SECTION = [k for k in COMPONENTS if k not in ("M", "Sseason")]


def forward_excess(close: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """その日の引けから horizon 営業日後までのリターンから、同じ日の全銘柄平均を引いたもの。"""
    fwd = close.shift(-horizon) / close - 1
    return fwd.sub(fwd.mean(axis=1), axis=0)


def _eligible(sc: Scores) -> pd.DataFrame:
    """流動性と上場期間だけを満たす銘柄(他の除外前の母集団)。"""
    return ~(sc.excluded["turnover"].fillna(True) | sc.excluded["listed"].fillna(True))


def factor_ic(ds: Dataset, sc: Scores, start: date, end: date, horizon: int = 60, step: int = 5) -> pd.DataFrame:
    fwd = forward_excess(ds.close, horizon)
    elig = _eligible(sc)
    dates = [d for d in ds.dates[::step] if start <= d <= end and d in fwd.index]
    dates = [d for d in dates if fwd.loc[d].notna().sum() > 10]
    rows = []
    items = [(k, sc.parts[k]) for k in CROSS_SECTION] + [("合計点(除外前)", sc.raw_total), ("合計点(除外後)", sc.total)]
    for name, panel in items:
        ics, top, zero = [], [], []
        for d in dates:
            m = elig.loc[d] & fwd.loc[d].notna() & panel.loc[d].notna()
            x, y = panel.loc[d][m], fwd.loc[d][m]
            if len(x) < 10 or x.nunique() < 2:
                continue
            ics.append(x.rank().corr(y.rank()))
            hi = x >= x.max() * 0.999 if name in COMPONENTS else x >= x.quantile(0.9)
            lo = x <= x.min() + 1e-9 if name in COMPONENTS else x <= x.quantile(0.5)
            top.append(y[hi].mean())
            zero.append(y[lo].mean())
        ics = pd.Series(ics, dtype=float).dropna()
        rows.append({
            "項目": LABELS.get(name, name), "IC平均": ics.mean() if len(ics) else np.nan,
            "t値": ics.mean() / ics.std() * np.sqrt(len(ics)) if len(ics) > 2 and ics.std() > 0 else np.nan,
            "上位の超過%": np.nanmean(top) * 100 if top else np.nan,
            "下位の超過%": np.nanmean(zero) * 100 if zero else np.nan,
            "日数": len(ics),
        })
    return pd.DataFrame(rows)


def exclusion_check(ds: Dataset, sc: Scores, start: date, end: date, horizon: int = 60, step: int = 5) -> pd.DataFrame:
    fwd = forward_excess(ds.close, horizon)
    elig = _eligible(sc)
    dates = [d for d in ds.dates[::step] if start <= d <= end]
    rows = []
    for k, mask in sc.excluded.items():
        if k in ("turnover", "listed"):
            continue
        ex_r, ok_r, share = [], [], []
        for d in dates:
            e = elig.loc[d] & fwd.loc[d].notna()
            mk = mask.loc[d].fillna(True).astype(bool)
            if e.sum() < 10:
                continue
            ex = fwd.loc[d][e & mk]
            ok = fwd.loc[d][e & ~mk]
            share.append(len(ex) / e.sum())
            if len(ex):
                ex_r.append(ex.mean())
            if len(ok):
                ok_r.append(ok.mean())
        rows.append({"除外条件": EXCLUSIONS[k], "除外した割合%": np.mean(share) * 100 if share else np.nan,
                     "除外した銘柄の超過%": np.mean(ex_r) * 100 if ex_r else np.nan,
                     "残した銘柄の超過%": np.mean(ok_r) * 100 if ok_r else np.nan})
    df = pd.DataFrame(rows)
    df["判定"] = np.where(df["除外した銘柄の超過%"] > df["残した銘柄の超過%"], "逆効果の疑い", "効いている")
    return df


def market_timing(ds: Dataset, sc: Scores, start: date, end: date, horizon: int = 60) -> pd.DataFrame:
    """局面ごと・月ごとの、その後 horizon 営業日の TOPIX リターン(%)。"""
    t = ds.topix.reindex(ds.dates).ffill()
    fwd = (t.shift(-horizon) / t - 1) * 100
    reg = sc.regime["regime"]
    idx = [d for d in ds.dates if start <= d <= end]
    df = pd.DataFrame({"regime": reg.reindex(idx), "fwd": fwd.reindex(idx),
                       "month": [d.month for d in idx]}).dropna()
    by_reg = df.groupby("regime")["fwd"].agg(["count", "mean"]).rename(columns={"count": "日数", "mean": "その後60日のTOPIX%"})
    by_reg["Mの点"] = [rg.M_POINTS.get(r) for r in by_reg.index]
    df["季節"] = df["month"].map(lambda m: "10〜11月(加点)" if m in (10, 11) else "7〜8月(減点)" if m in (7, 8) else "その他")
    by_season = df.groupby("季節")["fwd"].agg(["count", "mean"]).rename(columns={"count": "日数", "mean": "その後60日のTOPIX%"})
    return by_reg.reset_index().rename(columns={"regime": "局面"}), by_season.reset_index()


def _with(sc: Scores, drop_part: str | None = None, drop_excl: str | None = None, p: Params | None = None) -> Scores:
    parts = dict(sc.parts)
    if drop_part:
        parts[drop_part] = parts[drop_part] * 0
    raw = sum(parts[k].fillna(0) for k in COMPONENTS).where(sc.features["close"].notna())
    excl = {k: v for k, v in sc.excluded.items() if k != drop_excl}
    mask = None
    for m in excl.values():
        m = m.fillna(True) if isinstance(m, pd.DataFrame) else m
        mask = m if mask is None else (mask | m)
    regime = sc.regime
    if drop_part == "M":   # 局面判定そのものを外す(売買の切り替えも止める)
        regime = sc.regime.assign(regime=rg.NORMAL)
    return Scores(total=raw.where(~mask), raw_total=raw, parts=parts, excluded=sc.excluded, regime=regime,
                  features=sc.features)


def ablation(ds: Dataset, sc: Scores, base: Params, start: date, end: date, capital: float, lot: int,
             progress=None) -> pd.DataFrame:
    """既定の設定から1つずつ外して、全期間の成績がどう変わるか。"""
    variants: list[tuple[str, Scores, Params]] = [("既定(42ルールすべて)", sc, base)]
    for k in COMPONENTS:
        if k not in sc.parts or not float(sc.parts[k].max().max() or 0):
            continue   # 配点0の項目(きっかけ等)は外しても同じなので飛ばす
        note = "(局面による売買の切替も止める)" if k == "M" else ""
        variants.append((f"採点から外す: {LABELS[k]}{note}", _with(sc, drop_part=k), base))
    for k in EXCLUSIONS:
        if k in ("turnover", "listed"):
            continue
        variants.append((f"除外をやめる: {EXCLUSIONS[k]}", _with(sc, drop_excl=k), base))
    trade = [
        ("損切りなし #30", base.with_(use_stop=False)),
        ("時間切れなし #32", base.with_(time_stop_days=10_000)),
        ("リスクリワード条件なし #20", base.with_(min_rr=0.0)),
        ("監視リストなし #4", base.with_(use_watchlist=False)),
        ("現金の下限なし #33", base.with_(cash_min=0.0, cash_min_overheat=0.0)),
        ("1銘柄10%・最大10銘柄 #34", base.with_(max_position=0.10, max_positions=10, max_trade_loss=0.02)),
        ("利確を+50/100/150%に #26", base.with_(tp_normal=(0.50, 1.00, 1.50))),
        ("合格点を60点に #9", base.with_(min_score=60)),
    ]
    for name, p in trade:
        variants.append((f"売買を変える: {name}", sc, p))
    rows = []
    for name, s, p in variants:
        res = Trader(ds, s, p, capital=capital, lot=lot).run(start, end)
        res.equity.attrs["capital"] = capital
        m = bt.metrics(res, ds.topix)
        rows.append({"変更": name, "TOPIX超過(年率)%": m.get("excess_annual_pct"), "年率%": m.get("annual_return_pct"),
                     "最大DD%": m.get("max_drawdown_pct"), "投資比率%": m.get("exposure_pct"),
                     "銘柄数": m.get("positions"), "勝率%": m.get("win_rate_pct")})
        if progress:
            progress(rows[-1])
    df = pd.DataFrame(rows)
    df["既定との差"] = df["TOPIX超過(年率)%"] - df["TOPIX超過(年率)%"].iloc[0]
    return df


def run_analysis(ds: Dataset, start: date, end: date, capital: float = 10_000_000, lot: int = 1,
                 progress=None) -> dict:
    base = Params()
    sc = scoring.compute(ds, base)
    reg, season = market_timing(ds, sc, start, end)
    return {
        "period": (start, end),
        "ic": factor_ic(ds, sc, start, end),
        "exclusions": exclusion_check(ds, sc, start, end),
        "regime": reg, "season": season,
        "ablation": ablation(ds, sc, base, start, end, capital, lot, progress),
    }


def format_analysis(a: dict) -> str:
    fmt = lambda df: df.to_string(index=False, float_format=lambda v: f"{v:+.2f}")  # noqa: E731
    s, e = a["period"]
    return "\n".join([
        f"# ルールごとの効き目 {s}〜{e}", "",
        "## 1. 採点項目の予測力(その後60営業日の超過リターンとの順位相関)",
        "IC>0 なら点が高いほど上がった。|t値|>2 なら偶然ではなさそう。上位/下位 = 満点の銘柄/0点の銘柄のその後の超過リターン",
        fmt(a["ic"]), "",
        "## 2. 除外条件(除外した銘柄が残した銘柄より上がっていたら逆効果の疑い)",
        fmt(a["exclusions"]), "",
        "## 3. 相場の局面・季節性(その後60営業日のTOPIX)",
        fmt(a["regime"]), "", fmt(a["season"]), "",
        "## 4. 1つずつ外したときの全期間の成績(既定との差がプラス = そのルールが足を引っ張っている)",
        fmt(a["ablation"]), "",
    ])
