"""上岡ルールの採点(100点 = タイミング50・テクニカル30・銘柄20)と除外条件。

全銘柄を「日付×銘柄」の表で一度に計算する。d 日の点数は d 日の引けまでのデータだけで決まり、
翌営業日の寄付きの売買に使う(先読みなし)。決算は開示日の翌日から、信用残は申込日の4営業日後から使う。

各項目と配点は spec.Params。区分([本人]/[仮説])は spec.RULES を参照。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from stock_predictor import indicators as ind

from . import regime as rg
from .dataset import Dataset
from .spec import DOMESTIC_SECTORS, EXPORT_SECTORS, Params

COMPONENTS = ["P52w", "M", "R", "Sseason", "G25", "B", "T200", "Cmargin", "K3", "V", "Isector", "Rev", "Brk", "Sc"]
TIMING, TECHNICAL, STOCK = ["P52w", "M", "R", "Sseason", "Rev", "Brk", "Sc"], ["G25", "B", "T200", "Cmargin"], ["K3", "V", "Isector"]
EXCLUSIONS = {
    "turnover": "#6 売買代金1億円未満",
    "listed": "#7 上場250営業日未満",
    "dev25": "#13 25日線乖離+5%超(飛びつき)",
    "slope200": "#14 200日線が下向き(落ちるナイフ)",
    "k3": "#1 3増が0個(またはデータなし)",
    "gap": "#16 決算後の窓開け下落/三空",
}


def _rsi_wide(close: pd.DataFrame, n: int = 14) -> pd.DataFrame:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = gain / loss.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0)


def _lerp(x: pd.DataFrame, x_full: float, x_zero: float, full: float) -> pd.DataFrame:
    """x_full で満点、x_zero で 0 の直線(範囲外は端の値)。"""
    t = (x - x_zero) / (x_full - x_zero)
    return (t.clip(0, 1) * full).where(x.notna())


def _asof_panel(events: pd.DataFrame, value_cols: list[str], dates: pd.Index, codes: pd.Index,
                date_col: str, lag_days: int = 1) -> dict[str, pd.DataFrame]:
    """縦持ちのイベント(開示など)を、効力発生日以降に前方埋めした日付×銘柄の表にする。"""
    out = {}
    if events is None or events.empty:
        return {c: pd.DataFrame(np.nan, index=dates, columns=codes) for c in value_cols}
    ev = events.copy()
    ev["eff"] = pd.to_datetime(ev[date_col]) + pd.offsets.BDay(lag_days)
    ev["eff"] = ev["eff"].dt.date
    ev = ev.sort_values(["eff"]).drop_duplicates(["eff", "code"], keep="last")
    all_dates = pd.Index(sorted(set(dates) | set(ev["eff"])))
    for c in value_cols:
        w = ev.pivot(index="eff", columns="code", values=c).reindex(index=all_dates, columns=codes)
        out[c] = w.ffill().reindex(dates)
    return out


def _event_window(ev: pd.DataFrame, dates, codes, days: int) -> pd.DataFrame:
    """開示の翌営業日から days 営業日のあいだ True。"""
    out = pd.DataFrame(False, index=dates, columns=codes)
    if ev is None or ev.empty:
        return out
    idx = pd.Index(dates)
    for r in ev.itertuples(index=False):
        if r.code not in out.columns:
            continue
        i = idx.searchsorted(r.disc_date, side="right")   # 開示日の翌営業日から(先読みしない)
        if i < len(idx):
            out.iloc[i:i + days, out.columns.get_loc(r.code)] = True
    return out


def fundamentals_events(fins: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """開示ごとに 3増の数(#1)、会社予想の増収増益(#3)、予想EPS・BPS を計算する。"""
    if fins is None or fins.empty:
        e = pd.DataFrame(columns=["code", "disc_date"])
        return e.assign(k3=[], fcst_up=[], rev=[]), e.assign(f_eps=[]), e.assign(bps=[])
    f = fins.copy()
    for c in ("sales", "op", "div_ann", "f_sales", "f_op", "f_eps", "f_div_ann", "eps", "bps"):
        f[c] = pd.to_numeric(f[c], errors="coerce")
    f["fy"] = pd.to_datetime(f["fy_end"]).dt.year
    actual = f.dropna(subset=["sales"]).sort_values("disc_date").drop_duplicates(["code", "per_type", "fy"], keep="last")
    key = actual.set_index(["code", "per_type", "fy"])
    fy_div = actual[actual["per_type"] == "FY"].set_index(["code", "fy"])["div_ann"]
    rows = []
    for r in actual.itertuples(index=False):
        prev = key.loc[(r.code, r.per_type, r.fy - 1)] if (r.code, r.per_type, r.fy - 1) in key.index else None
        if prev is None:
            k3 = np.nan
        else:
            cur_div = r.div_ann if r.per_type == "FY" else r.f_div_ann
            prev_div = fy_div.get((r.code, r.fy - 1), np.nan)  # 前期の年間配当(実績)
            k3 = int(r.sales > prev.sales) + int(r.op > prev.op) + int(
                pd.notna(cur_div) and pd.notna(prev_div) and cur_div > prev_div)
        # 会社予想: 今期予想 > 前期実績(FY開示なら、翌期予想と当期実績を比べる)
        if r.per_type == "FY":
            base_s, base_o = r.sales, r.op
        elif (r.code, "FY", r.fy - 1) in key.index:
            last = key.loc[(r.code, "FY", r.fy - 1)]
            base_s, base_o = last.sales, last.op
        else:
            base_s = base_o = np.nan
        fcst_up = bool(pd.notna(r.f_sales) and pd.notna(base_s) and r.f_sales > base_s
                       and pd.notna(r.f_op) and pd.notna(base_o) and r.f_op > base_o)
        rows.append((r.code, r.disc_date, k3, fcst_up))
    ev = pd.DataFrame(rows, columns=["code", "disc_date", "k3", "fcst_up"])
    # 会社予想(営業利益)の修正: 同じ決算期の予想が前回の開示から何%変わったか
    fo = f.dropna(subset=["f_op"]).sort_values("disc_date")
    fo = fo[fo["f_op"] > 0]
    fo["prev"] = fo.groupby(["code", "fy_end"])["f_op"].shift(1)
    ev["rev"] = np.nan
    if len(fo):
        rv = fo.dropna(subset=["prev"]).assign(rev=lambda x: x["f_op"] / x["prev"] - 1)[["code", "disc_date", "rev"]]
        ev = pd.concat([ev, rv.assign(k3=np.nan, fcst_up=np.nan)], ignore_index=True)
    # 予想EPS・BPS は業績修正などで更新されるので、値のある最新の開示を使う
    fe = f.dropna(subset=["f_eps"])[["code", "disc_date", "f_eps"]]
    bp = f.dropna(subset=["bps"])[["code", "disc_date", "bps"]]
    return ev, fe, bp


@dataclass
class Scores:
    total: pd.DataFrame            # 点数(除外銘柄は NaN)
    raw_total: pd.DataFrame        # 除外前の点数
    parts: dict[str, pd.DataFrame]
    excluded: dict[str, pd.DataFrame]  # 除外理由ごとの True/False
    regime: pd.DataFrame
    features: dict[str, pd.DataFrame]

    def ranking(self, d, ds: Dataset, include_excluded: bool = False, limit: int | None = None) -> pd.DataFrame:
        row = (self.raw_total if include_excluded else self.total).loc[d].dropna().sort_values(ascending=False)
        if limit:
            row = row.head(limit)
        recs = []
        for code, score in row.items():
            rec = {"code": code, "name": ds.name_of(code), "sector": ds.sector_of(code), "score": round(score, 1)}
            for k in COMPONENTS:
                v = self.parts[k].at[d, code]
                rec[k] = None if pd.isna(v) else round(float(v), 1)
            rec["timing"] = sum(rec[k] or 0 for k in TIMING)
            rec["technical"] = sum(rec[k] or 0 for k in TECHNICAL)
            rec["stock"] = sum(rec[k] or 0 for k in STOCK)
            rec["excluded"] = ",".join(EXCLUSIONS[k] for k, m in self.excluded.items() if bool(m.at[d, code]))
            f = self.features
            rec["close"] = round(float(f["close"].at[d, code]), 1)
            rec["p52"] = _r(f["p52"].at[d, code], 3)
            rec["dev25_pct"] = _r(f["dev25"].at[d, code] * 100, 1)
            rec["rsi"] = _r(f["rsi"].at[d, code], 1)
            rec["k3_count"] = _r(f["k3"].at[d, code], 0)
            rec["per"] = _r(f["per"].at[d, code], 1)
            rec["pbr"] = _r(f["pbr"].at[d, code], 2)
            rec["margin_ratio"] = _r(f["margin_ratio"].at[d, code], 2)
            rec["fcst_up"] = bool(f["fcst_up"].at[d, code]) if pd.notna(f["fcst_up"].at[d, code]) else None
            rec["below_ma75"] = bool(f["close"].at[d, code] < f["sma75"].at[d, code])  # #15 押し目候補の印
            rec["sharp_drop"] = bool(f["drop2"].at[d, code] <= -0.07)  # #19 急落の印
            recs.append(rec)
        return pd.DataFrame(recs)


def _r(v, n):
    return None if pd.isna(v) else round(float(v), n)


def compute(ds: Dataset, p: Params, regime_mode: str = "full") -> Scores:
    c, o, h, l = ds.close, ds.open, ds.high, ds.low
    dates, codes = c.index, c.columns
    sma5, sma25, sma75, sma200 = (ind.sma(c, n) for n in (5, 25, 75, 200))
    slope200 = sma200 / sma200.shift(60) - 1
    dev25 = c / sma25 - 1
    hi52 = h.rolling(250, min_periods=200).max()
    lo52 = l.rolling(250, min_periods=200).min()
    p52 = ((c - lo52) / (hi52 - lo52).replace(0, np.nan))
    rsi = _rsi_wide(c)
    rsi_min = rsi.rolling(p.rsi_lookback, min_periods=1).min()
    std20 = c.rolling(20, min_periods=20).std()
    lower = c.rolling(20, min_periods=20).mean() - 2 * std20
    below = (c <= lower)
    below5 = below.astype(float).rolling(5, min_periods=1).max() > 0
    below10 = below.astype(float).rolling(10, min_periods=1).max() > 0
    turnover25 = ds.turnover.rolling(25, min_periods=20).mean()
    listed = c.notna().cumsum()
    ret126 = c / c.shift(126) - 1
    ret20 = c / c.shift(20) - 1
    drop2 = c / c.shift(2) - 1

    # --- 決算(#1 3増、#3 会社予想、#2 割安)
    ev, fe, bp = fundamentals_events(ds.fins)
    k3 = _asof_panel(ev[ev["k3"].notna() | ev["fcst_up"].notna()] if "rev" in ev else ev,
                     ["k3", "fcst_up"], dates, codes, "disc_date")
    k3_cnt, fcst_up = k3["k3"], k3["fcst_up"]
    rev_up = _event_window(ev[(ev["rev"] >= p.rev_min)] if "rev" in ev else ev.iloc[0:0], dates, codes, p.rev_days)
    f_eps = _asof_panel(fe, ["f_eps"], dates, codes, "disc_date")["f_eps"]
    bps = _asof_panel(bp, ["bps"], dates, codes, "disc_date")["bps"]
    per = (c / f_eps).where(f_eps > 0)
    pbr = (c / bps).where(bps > 0)
    sectors = pd.Series({cd: ds.sector_of(cd) for cd in codes})
    per_med = per.T.groupby(sectors).transform("median").T

    # --- 信用残(#17)。申込日(金曜)→公表は翌週火曜ごろなので4営業日遅らせる
    mg = ds.margin.copy()
    if not mg.empty:
        mg = mg.sort_values("date")
        mg["ratio"] = mg["long"] / mg["short"].replace(0, np.nan)
        mg["chg4"] = mg.groupby("code")["long"].pct_change(4)
    mp = _asof_panel(mg if not mg.empty else None, ["ratio", "chg4"], dates, codes, "date", lag_days=4)
    margin_ratio, margin_chg4 = mp["ratio"], mp["chg4"]

    # --- 局面(#37〜#41)
    vix = ds.macro["vix"] if ds.macro is not None and "vix" in ds.macro else None
    reg = rg.classify(ds.topix.reindex(dates).ffill(), p, vix, regime_mode)

    parts: dict[str, pd.DataFrame] = {}
    # タイミング 50
    p52_pts = _lerp(p52, p.p52_full, p.p52_zero, p.w_p52)
    parts["P52w"] = p52_pts.where(k3_cnt >= p.k3_min_for_p52, 0.0)                      # #8 #11
    parts["M"] = pd.DataFrame(np.repeat(reg["m_points"].to_numpy()[:, None] * p.w_market / 15, len(codes), 1),
                              index=dates, columns=codes)
    rsi_cross = (rsi_min < p.rsi_low) & (rsi > p.rsi_low)
    boll_rev = below10 & (c > sma5)
    parts["R"] = pd.DataFrame(np.where(rsi_cross | boll_rev, p.w_reversal,
                                       np.where(c > sma5, p.w_reversal / 2, 0.0)), index=dates, columns=codes)  # #12
    month = pd.Series([d.month for d in dates], index=dates)
    season = month.map(lambda m: p.w_season if m in (10, 11) else 0.0 if m in (7, 8) else p.w_season * 0.4)
    parts["Sseason"] = pd.DataFrame(np.repeat(season.to_numpy()[:, None], len(codes), 1), index=dates, columns=codes)  # #18
    # テクニカル 30
    g25 = pd.DataFrame(np.where(dev25 <= 0, p.w_dev25, 0.0), index=dates, columns=codes)
    g25 = g25.where(dev25 <= 0, _lerp(dev25, 0.0, p.max_dev25, p.w_dev25))
    parts["G25"] = g25.where(dev25.notna())                                                 # #13
    parts["B"] = below5.astype(float) * p.w_boll
    parts["T200"] = pd.DataFrame(np.where(slope200 > 0, p.w_t200, np.where(slope200 >= p.min_slope200, p.w_t200 / 2, 0.0)),
                                 index=dates, columns=codes).where(slope200.notna())         # #14
    cm = pd.DataFrame(np.where(margin_ratio <= p.margin_good, p.w_margin,
                               np.where(margin_ratio <= p.margin_bad, p.w_margin * 0.6, 0.0)), index=dates, columns=codes)
    cm = cm.where(margin_ratio.notna(), p.w_margin * 0.6)  # 信用残なし(貸借でない銘柄など)は中間点 [仮説]
    surge = (ret20 <= p.margin_fall) & (margin_chg4 >= p.margin_surge)
    parts["Cmargin"] = cm.where(~surge, 0.0)                                                # #17
    # 銘柄 20
    parts["K3"] = pd.DataFrame(np.select([k3_cnt >= 3, k3_cnt == 2, k3_cnt == 1], [p.w_k3, p.w_k3 / 2, p.w_k3 / 5], 0.0),
                               index=dates, columns=codes)                                  # #1
    v = (per <= per_med).astype(float) * (p.w_value * 0.6) + (pbr <= p.pbr_max).astype(float) * (p.w_value * 0.4)
    sect_ret = ret126.T.groupby(sectors).median().T     # 業種の6か月リターン(構成銘柄の中央値)
    sect_rank = sect_ret.rank(axis=1, pct=True)
    isec = pd.DataFrame(index=dates, columns=codes, dtype=float)
    for sname, cols in sectors.groupby(sectors).groups.items():
        rk = sect_rank[sname] if sname in sect_rank else pd.Series(np.nan, index=dates)
        val = np.where(rk >= 2 / 3, p.w_sector, np.where(rk >= 1 / 3, p.w_sector * 0.4, 0.0))
        isec.loc[:, list(cols)] = np.repeat(val[:, None], len(cols), 1)
    if regime_mode == "full" and ds.macro is not None:
        if "usdjpy" in ds.macro:   # #42 為替補正
            fx = ds.macro["usdjpy"].reindex(dates).ffill()
            fx20 = fx / fx.shift(20) - 1
            exp_cols = [cd for cd in codes if sectors[cd] in EXPORT_SECTORS]
            dom_cols = [cd for cd in codes if sectors[cd] in DOMESTIC_SECTORS]
            isec.loc[fx20 > p.fx_move, exp_cols] += p.fx_bonus
            isec.loc[fx20 < -p.fx_move, dom_cols] += p.fx_bonus
            isec = isec.clip(upper=p.w_sector)
        if "us10y" in ds.macro:    # #42 金利補正
            r = ds.macro["us10y"].reindex(dates).ffill()
            shock = (r - r.shift(20)) > p.rate_move
            high_per = per > per_med * p.high_per_mult
            pen = high_per & pd.DataFrame(np.repeat(shock.to_numpy()[:, None], len(codes), 1), index=dates, columns=codes)
            v = (v - pen.astype(float) * p.rate_penalty).clip(lower=0)
    parts["V"] = v                                                                         # #2
    parts["Isector"] = isec                                                                # #5
    # きっかけ [仮説]: 上方修正、底値圏からの75日線上抜け(うねりの転換)
    parts["Rev"] = rev_up.astype(float) * p.w_rev
    low_recent = (p52 <= p.breakout_p52).astype(float).rolling(60, min_periods=1).max() > 0
    cross75 = (c > sma75) & (c.shift(1) <= sma75.shift(1))
    recent_cross = cross75.astype(float).rolling(p.breakout_days, min_periods=1).max() > 0
    parts["Brk"] = (low_recent & recent_cross & (c > sma75) & (sma25 > sma25.shift(5))).astype(float) * p.w_breakout
    # サプライチェーン [仮説]: 大口顧客の上方修正・好決算・株価急伸から supply_days 営業日、仕入先に加点
    if p.w_supply and ds.supply_rel is not None:
        from . import supply
        parts["Sc"] = supply.panel(supply.supplier_events(ds, p), dates, codes, p.supply_days) * p.w_supply
    else:
        parts["Sc"] = pd.DataFrame(0.0, index=dates, columns=codes)

    raw_total = sum(parts[k].fillna(0) for k in COMPONENTS)
    w_sum = (p.w_p52 + p.w_market + p.w_reversal + p.w_season + p.w_dev25 + p.w_boll + p.w_t200 + p.w_margin
             + p.w_k3 + p.w_value + p.w_sector + p.w_rev + p.w_breakout + p.w_supply)
    if w_sum > 0 and abs(w_sum - 100) > 1e-9:   # 配点を変えても満点を100点にそろえる
        raw_total = raw_total * (100 / w_sum)
    raw_total = raw_total.where(c.notna())

    # --- 除外条件
    ex = {
        "turnover": ~(turnover25 >= p.min_turnover),
        "listed": listed < p.min_listed_days,
        "dev25": ~(dev25 <= p.max_dev25),
        "slope200": ~(slope200 >= p.min_slope200) | ((c < sma200) & (slope200 < 0) if p.strict_200 else False),
        "k3": ~(k3_cnt >= 1),
        "gap": _gap_block(o, l, ds.fins, p),
    }
    mask = None
    for m in ex.values():
        m = m.fillna(True) if isinstance(m, pd.DataFrame) else m
        mask = m if mask is None else (mask | m)
    total = raw_total.where(~mask)
    feats = dict(close=c, sma5=sma5, sma25=sma25, sma75=sma75, sma200=sma200, p52=p52, hi52=hi52, lo52=lo52,
                 dev25=dev25, rsi=rsi, k3=k3_cnt, fcst_up=fcst_up, per=per, pbr=pbr, margin_ratio=margin_ratio,
                 drop2=drop2, slope200=slope200)
    # 全銘柄・長期間でもメモリに収まるよう、表を単精度にする
    f32 = lambda df: df.astype("float32") if isinstance(df, pd.DataFrame) else df  # noqa: E731
    parts = {k: f32(v) for k, v in parts.items()}
    feats = {k: (v if k == "fcst_up" else f32(v)) for k, v in feats.items()}
    return Scores(total=f32(total), raw_total=f32(raw_total), parts=parts, excluded=ex, regime=reg, features=feats)


def _gap_block(o: pd.DataFrame, l: pd.DataFrame, fins: pd.DataFrame, p: Params) -> pd.DataFrame:
    """#16 決算後(開示から3営業日以内)の窓開け下落 → 10営業日買わない。3日連続の窓開け下落(三空) → 20営業日。"""
    gap = o < l.shift(1)
    sanku = gap & gap.shift(1, fill_value=False) & gap.shift(2, fill_value=False)
    near_disc = pd.DataFrame(False, index=o.index, columns=o.columns)
    if fins is not None and not fins.empty:
        ev = fins[["code", "disc_date"]].drop_duplicates()
        ev = ev[ev["code"].isin(o.columns)]
        idx = pd.Index(o.index)
        for r in ev.itertuples(index=False):
            i = idx.searchsorted(r.disc_date)
            if i < len(idx):
                near_disc.iloc[i:i + 4, near_disc.columns.get_loc(r.code)] = True
    after_earn_gap = gap & near_disc
    block = (after_earn_gap.astype(float).rolling(p.gap_block_days, min_periods=1).max() > 0) | \
            (sanku.astype(float).rolling(p.sanku_block_days, min_periods=1).max() > 0)
    return block
