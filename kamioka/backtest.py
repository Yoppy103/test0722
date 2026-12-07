"""バックテスト: 前半(調整期間)で閾値を選び、後半(検証期間)で一度だけ成績を測る。

  1. 調整期間で、閾値の候補(GRID)を総当たりし、TOPIX超過リターンが最も高い組を選ぶ
  2. 検証期間で「本人の比重どおりの既定値」「調整後の値」をそれぞれ新しい資金で実行し、TOPIXと比べる
  3. 検証期間で地合い判定の有無を比べる(なし / 指数トレンドのみ / 全部入り)

検証期間の結果を見て閾値を直したら、その期間はもう検証には使えない(設計書のとおり)。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from . import scoring
from .dataset import Dataset
from .spec import Params
from .trader import Result, Trader

GRID = {
    "min_score": [60, 65, 70, 75],
    "add2,add3": [(-0.08, -0.15), (-0.10, -0.20)],
}
GRID_TOPN = {   # 「上位N銘柄」方式の版では、点数の下限の代わりに N を調整する
    "top_n_daily": [5, 10, 20],
    "add2,add3": [(-0.08, -0.15), (-0.10, -0.20)],
}
GRID_WIDE = {    # 分散拡大版: 毎日の上位N と 同時保有の上限 を一緒に調整する
    "top_n_daily": [5, 10, 20],
    "max_positions": [40, 60, 80],
}
GRID_RETUNE = {  # 再調整: 本人の数値(3増・3分割・利確+50%前後・現金2〜3割・1銘柄5%)は固定し、[仮説]の閾値だけを動かす
    "top_n_daily": [5, 10, 20],             # 毎日の候補数(#9 の代わり)
    "max_positions": [60, 100],             # 同時保有(本人は約120銘柄)
    "add2,add3": [(-0.08, -0.15), (-0.10, -0.20)],   # #23 買い増しの下落幅
    "stop_from_add3": [-0.10, -0.15],       # #30 3回目からの損切り幅
    "min_rr": [0.5, 1.0],                   # #20 リスクリワードの下限
}
GRID_FOCUS = {   # 集中版: きっかけの点数 × 集中度 × 毎日の候補数 × 戦時の予算
    "w_rev,w_breakout": [(0, 0), (10, 10)],
    "max_positions,max_position,max_trade_loss": [(60, 0.05, 0.01), (20, 0.10, 0.02), (12, 0.15, 0.03)],
    "top_n_daily": [3, 10],
    "war_budget_mult": [1.0, 2.0],
}
GRID_SUPPLY = {  # サプライチェーン版: 加点の大きさ × 加点を続ける日数(売買ルールは分散拡大版の既定値)
    "w_supply": [5, 10, 20],
    "supply_days": [10, 20, 60],
}
GRIDS = {"none": {}, "focus": GRID_FOCUS, "supply": GRID_SUPPLY,   # 調整しない(既定値だけ。年ごとの成績を早く見たいとき)
         "default": GRID, "topn": GRID_TOPN, "wide": GRID_WIDE, "retune": GRID_RETUNE}


def metrics(res: Result, topix: pd.Series) -> dict:
    eq = res.equity
    if eq.empty:
        return {"days": 0}
    start, end = eq.index[0], eq.index[-1]
    years = max((pd.Timestamp(end) - pd.Timestamp(start)).days / 365.25, 1 / 365.25)
    total = eq.iloc[-1] / _capital(res) - 1
    t = topix.reindex(eq.index).ffill()
    t_total = t.iloc[-1] / t.iloc[0] - 1 if t.notna().all() else np.nan
    daily = eq.pct_change().dropna()
    tdaily = t.pct_change().dropna()
    dd = (eq / eq.cummax() - 1).min()
    tdd = (t / t.cummax() - 1).min()
    ex = (daily - tdaily.reindex(daily.index)).dropna()
    tr = res.trades_frame()
    closed = tr[tr["exit_reason"] != "open_at_end"] if len(tr) else tr
    rets = tr["return_pct"].dropna() if len(tr) else pd.Series(dtype=float)
    wins, losses = rets[rets > 0], rets[rets <= 0]
    ann = (1 + total) ** (1 / years) - 1
    t_ann = (1 + t_total) ** (1 / years) - 1 if t_total == t_total else np.nan
    out = {
        "start": str(start), "end": str(end), "days": len(eq),
        "total_return_pct": total * 100, "annual_return_pct": ann * 100,
        "topix_return_pct": t_total * 100, "topix_annual_pct": t_ann * 100,
        "excess_annual_pct": (ann - t_ann) * 100,
        "information_ratio": float(ex.mean() / ex.std() * np.sqrt(252)) if len(ex) > 1 and ex.std() > 0 else np.nan,
        "sharpe": float(daily.mean() / daily.std() * np.sqrt(252)) if len(daily) > 1 and daily.std() > 0 else np.nan,
        "max_drawdown_pct": dd * 100, "topix_max_drawdown_pct": tdd * 100,
        "positions": len(tr), "closed": len(closed),
        "win_rate_pct": len(wins) / len(rets) * 100 if len(rets) else np.nan,
        "payoff": float(wins.mean() / -losses.mean()) if len(wins) and len(losses) and losses.mean() < 0 else np.nan,
        "avg_return_pct": float(rets.mean()) if len(rets) else np.nan,
        "exposure_pct": float((1 - res.cash / eq).mean() * 100) if res.cash is not None and len(res.cash) else np.nan,
        "turnover": float(tr["invested"].sum() / eq.mean() / years) if len(tr) else 0.0,
        "skipped_lot": res.skipped_lot,
        "exit_reasons": _counts(tr["exit_reason"]) if len(tr) else {},
        "entry_regimes": _counts(tr["entry_regime"]) if len(tr) else {},
        "regime_days": _counts(res.regime),
    }
    if len(tr) >= 5:   # 点数が高いほど本当に上がったか(順位相関)
        out["score_return_spearman"] = float(tr[["score", "return_pct"]].rank().corr().iloc[0, 1])
    return out


def _counts(s: pd.Series) -> dict:
    return {str(k): int(v) for k, v in s.value_counts().items()}


def _capital(res: Result) -> float:
    return res.equity.attrs.get("capital", res.equity.iloc[0])


def run(ds: Dataset, p: Params, start: date, end: date, capital: float, lot: int, regime_mode: str = "full",
        scores: scoring.Scores | None = None) -> Result:
    sc = scores or scoring.compute(ds, p, regime_mode)
    res = Trader(ds, sc, p, capital=capital, lot=lot).run(start, end)
    res.equity.attrs["capital"] = capital
    return res


def grid(base: Params):
    g = GRIDS[base.grid_name] if base.grid_name else (GRID_TOPN if base.top_n_daily else GRID)
    keys = list(g)
    for combo in itertools.product(*(g[k] for k in keys)):
        kw = {}
        for k, v in zip(keys, combo):
            if "," in k:
                kw.update(dict(zip(k.split(","), v)))
            else:
                kw[k] = v
        yield base.with_(**kw)


@dataclass
class Report:
    train: tuple[date, date]
    test: tuple[date, date]
    tuning: pd.DataFrame
    best: Params
    test_default: dict
    test_tuned: dict
    ablation: dict
    default_result: Result
    tuned_result: Result
    train_default: dict | None = None   # 調整期間(in-sample)の成績。検証期間と比べて過学習を見る
    train_tuned: dict | None = None
    yearly: pd.DataFrame | None = None  # 既定値で全期間を通して運用したときの1年ごとの成績
    full_result: Result | None = None


def _score_key(p: Params) -> tuple:
    return (p.strict_200, p.w_rev, p.w_breakout, p.w_supply, p.supply_days, p.supply_jump, p.supply_earn_jump)


def split_dates(ds: Dataset, start: date, end: date, train_frac: float) -> tuple[tuple[date, date], tuple[date, date]]:
    ds_dates = [d for d in ds.dates if start <= d <= end]
    if len(ds_dates) < 20:
        raise ValueError("期間内の営業日が少なすぎます")
    k = int(len(ds_dates) * train_frac)
    return (ds_dates[0], ds_dates[k - 1]), (ds_dates[k], ds_dates[-1])


def walk_forward(ds: Dataset, start: date, end: date, base: Params | None = None, train_frac: float = 2 / 3,
                 capital: float = 10_000_000, lot: int = 100, progress=None,
                 min_trades: int = 5) -> Report:
    base = base or Params()
    (tr0, tr1), (te0, te1) = split_dates(ds, start, end, train_frac)
    rows, cache = [], {}
    best, best_val, best_m, base_m = base, -np.inf, None, None
    for p in grid(base):
        key = _score_key(p)   # 採点の結果が変わる閾値だけ再計算する
        if key not in cache:
            cache[key] = scoring.compute(ds, p)
        m = metrics(run(ds, p, tr0, tr1, capital, lot, scores=cache[key]), ds.topix)
        val = m.get("excess_annual_pct", np.nan)
        rows.append({"min_score": p.min_score, "top_n_daily": p.top_n_daily, "max_positions": p.max_positions,
                     "add2": p.add2, "add3": p.add3, "stop_from_add3": p.stop_from_add3, "min_rr": p.min_rr,
                     "w_rev": p.w_rev, "w_supply": p.w_supply, "supply_days": p.supply_days, "max_position": p.max_position, "war_budget_mult": p.war_budget_mult,
                     "strict_200": p.strict_200,
                     "excess_annual_pct": val, "max_drawdown_pct": m.get("max_drawdown_pct"),
                     "positions": m.get("positions")})
        if progress:
            progress(rows[-1])
        # 取引がほとんど無い組は「何もしない」ので、下げ相場で良く見えてしまう。最低件数を求める
        if p == base:
            base_m = m
        if val == val and (m.get("positions") or 0) >= min_trades and val > best_val:
            best, best_val, best_m = p, val, m
    full = lambda p: cache.get(_score_key(p))  # noqa: E731  採点は全期間で一度だけ計算して使い回す
    default_res = run(ds, base, te0, te1, capital, lot, scores=full(base))
    tuned_res = run(ds, best, te0, te1, capital, lot, scores=full(best))
    ablation = {"full": metrics(default_res, ds.topix)}
    for mode in ("none", "trend"):
        ablation[mode] = metrics(run(ds, base, te0, te1, capital, lot, regime_mode=mode), ds.topix)
    if base_m is None:
        base_m = metrics(run(ds, base, tr0, tr1, capital, lot, scores=full(base)), ds.topix)
    full_res = run(ds, base, tr0, te1, capital, lot, scores=full(base))
    return Report((tr0, tr1), (te0, te1), pd.DataFrame(rows), best, metrics(default_res, ds.topix),
                  metrics(tuned_res, ds.topix), ablation, default_res, tuned_res,
                  train_default=base_m, train_tuned=best_m or base_m,
                  yearly=yearly_returns(full_res.equity, ds.topix, te0), full_result=full_res)


def yearly_returns(eq: pd.Series, topix: pd.Series, test_start=None) -> pd.DataFrame:
    """全期間を通して運用した資産を、開始日から1年ずつに区切ったリターン(TOPIX と比較)。"""
    if eq.empty:
        return pd.DataFrame()
    idx = pd.to_datetime(pd.Index(eq.index))
    e = pd.Series(eq.values, index=idx)
    t = topix.copy()
    t.index = pd.to_datetime(pd.Index(t.index))
    t = t.reindex(idx).ffill()
    rows, s = [], idx[0]
    while s < idx[-1]:
        nxt = s + pd.DateOffset(years=1)
        seg = idx[(idx >= s) & (idx <= nxt)]
        if len(seg) < 20:
            break
        a, b = seg[0], seg[-1]
        r, tr = e[b] / e[a] - 1, t[b] / t[a] - 1
        part = "検証" if test_start is not None and a.date() >= test_start else "調整"
        rows.append({"期間": f"{a.date()}〜{b.date()}", "区分": part, "リターン%": round(r * 100, 1),
                     "TOPIX%": round(tr * 100, 1), "差%": round((r - tr) * 100, 1)})
        s = seg[-1]
    return pd.DataFrame(rows)
