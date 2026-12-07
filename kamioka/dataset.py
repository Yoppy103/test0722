"""採点・バックテストの入力データ(全銘柄を日付×銘柄の表で持つ)。

J-Quants から作る(`kamioka.jquants_data.load_dataset`)か、テスト・デモ用に擬似データを作る(`synthetic_dataset`)。
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import numpy as np
import pandas as pd

FIN_COLUMNS = ["code", "disc_date", "per_type", "fy_end", "sales", "op", "div_ann", "f_sales", "f_op",
               "f_eps", "f_div_ann", "eps", "bps"]


@dataclass
class Dataset:
    """
    open/high/low/close/volume/turnover: index=date(昇順), columns=銘柄コード(4桁文字列)。分割調整済み。
    listings: index=code, 列 name, sector33(33業種名)
    fins: 決算短信サマリー(FIN_COLUMNS)。disc_date は開示日。開示日の翌営業日から判断に使う
    margin: 信用取引週末残高 date, code, long, short(申込日。公表の遅れは features 側で考慮)
    topix: TOPIX終値(index=date)
    macro: 任意。index=date, 列 usdjpy, us10y, vix のうち取得できたもの
    events: 任意。FOMC・日銀会合・米雇用統計・米CPI の日付
    """
    open: pd.DataFrame
    high: pd.DataFrame
    low: pd.DataFrame
    close: pd.DataFrame
    volume: pd.DataFrame
    turnover: pd.DataFrame
    listings: pd.DataFrame
    fins: pd.DataFrame
    margin: pd.DataFrame
    topix: pd.Series
    macro: Optional[pd.DataFrame] = None
    events: set = field(default_factory=set)
    supply_rel: Optional[pd.DataFrame] = None     # 任意: 取引先の表(kamioka.supply)
    foreign_close: Optional[pd.DataFrame] = None  # 任意: 海外の顧客と指数の終値(現地の日付)

    @property
    def dates(self) -> list[date]:
        return list(self.close.index)

    @property
    def codes(self) -> list[str]:
        return list(self.close.columns)

    def sector_of(self, code: str) -> str:
        try:
            return str(self.listings.at[code, "sector33"])
        except KeyError:
            return "不明"

    def name_of(self, code: str) -> str:
        try:
            return str(self.listings.at[code, "name"])
        except KeyError:
            return ""


def from_long_bars(bars: pd.DataFrame, listings: pd.DataFrame, fins: pd.DataFrame, margin: pd.DataFrame,
                   topix: pd.Series, macro: Optional[pd.DataFrame] = None, events: Optional[set] = None) -> Dataset:
    """縦持ちの日足(date, code, open, high, low, close, volume, turnover)から Dataset を作る。"""
    bars = bars.drop_duplicates(["date", "code"], keep="last")
    wide = {c: bars.pivot(index="date", columns="code", values=c).sort_index()
            for c in ("open", "high", "low", "close", "volume", "turnover")}
    cols = wide["close"].columns
    for k in wide:
        wide[k] = wide[k].reindex(columns=cols)
    return Dataset(**wide, listings=listings, fins=fins if len(fins) else pd.DataFrame(columns=FIN_COLUMNS),
                   margin=margin if len(margin) else pd.DataFrame(columns=["date", "code", "long", "short"]),
                   topix=topix.sort_index(), macro=macro, events=events or set())


SYN_SECTORS = ["輸送用機器", "電気機器", "機械", "小売業", "情報・通信業", "化学", "銀行業", "卸売業"]


def synthetic_dataset(n_codes: int = 60, start: date = date(2022, 1, 3), end: date = date(2025, 12, 30),
                      seed: int = 1, crash: tuple[date, date] | None = (date(2024, 7, 1), date(2024, 8, 20))) -> Dataset:
    """オフライン確認用の擬似データ。銘柄ごとに「うねり」(周期的な上下)と業績を持たせ、指定期間に暴落を入れる。"""
    rng = np.random.default_rng(seed)
    days = [d.date() for d in pd.bdate_range(start, end)]
    n = len(days)
    market = np.zeros(n)
    for i, d in enumerate(days):
        mu = 0.0004
        if crash and crash[0] <= d <= crash[1]:
            mu = -0.006
        market[i] = rng.normal(mu, 0.009)
    data = {k: {} for k in ("open", "high", "low", "close", "volume", "turnover")}
    listings, fins, margin = [], [], []
    for j in range(n_codes):
        code = str(1300 + j * 7)
        r = np.random.default_rng(zlib.crc32(f"{code}|{seed}".encode()))
        sector = SYN_SECTORS[j % len(SYN_SECTORS)]
        listings.append((code, f"擬似銘柄{j:02d}", sector))
        period = r.uniform(120, 300)
        amp = r.uniform(0.004, 0.012)
        phase = r.uniform(0, 2 * np.pi)
        beta = r.uniform(0.6, 1.4)
        quality = r.uniform(-0.3, 0.6)  # 業績の伸び傾向
        price = r.uniform(300, 3000)
        o_, h_, l_, c_, v_ = [], [], [], [], []
        for i in range(n):
            cyc = amp * np.cos(2 * np.pi * i / period + phase)
            ret = beta * market[i] + cyc + quality * 0.0004 + r.normal(0, 0.012)
            o = price * (1 + r.normal(0, 0.004))
            c = max(1.0, o * (1 + ret))
            h = max(o, c) * (1 + abs(r.normal(0, 0.006)))
            l = min(o, c) * (1 - abs(r.normal(0, 0.006)))
            vol = float(r.integers(100_000, 1_500_000))
            o_.append(o); h_.append(h); l_.append(l); c_.append(c); v_.append(vol)
            price = c
        for k, arr in (("open", o_), ("high", h_), ("low", l_), ("close", c_), ("volume", v_)):
            data[k][code] = arr
        data["turnover"][code] = list(np.array(c_) * np.array(v_))
        # 四半期決算(5・8・11・2月の中旬に開示)
        sales, op, div = r.uniform(1e10, 1e11), None, r.uniform(10, 60)
        op = sales * r.uniform(0.04, 0.15)
        hist = {}
        y0 = start.year - 1
        for y in range(y0, end.year + 1):
            for q, (m, per) in enumerate(((5, "FY"), (8, "1Q"), (11, "2Q"), (2, "3Q"))):
                dy = y + (1 if m == 2 else 0)
                disc = date(dy, m, 14)
                g = quality * 0.1 + r.normal(0, 0.08)
                key = per
                prev = hist.get(key)
                s = (prev[0] if prev else sales) * (1 + g)
                p = (prev[1] if prev else op) * (1 + g + r.normal(0, 0.05))
                dv = (prev[2] if prev else div) * (1 + (0.05 if g > 0 else -0.03 if g < -0.05 else 0))
                hist[key] = (s, p, dv)
                fy_end = date(y, 3, 31) if per == "FY" else date(y + 1, 3, 31)
                eps = p * 0.7 / 1e8
                fins.append((code, disc, per, fy_end, s, p, dv if per == "FY" else np.nan, s * 1.05, p * 1.05,
                             eps * 1.05 * (4 if per != "FY" else 1), dv, eps, r.uniform(200, 3000)))
        for i in range(0, n, 5):
            lv = r.uniform(1e5, 2e6)
            margin.append((days[i], code, lv, lv / r.uniform(0.8, 8)))
    wide = {k: pd.DataFrame(v, index=days) for k, v in data.items()}
    lst = pd.DataFrame(listings, columns=["code", "name", "sector33"]).set_index("code")
    fin_df = pd.DataFrame(fins, columns=FIN_COLUMNS)
    fin_df = fin_df[fin_df["disc_date"] <= end]
    mg = pd.DataFrame(margin, columns=["date", "code", "long", "short"])
    topix = pd.Series(1800 * np.cumprod(1 + market), index=days)
    macro_r = np.random.default_rng(seed + 99)
    macro = pd.DataFrame({"usdjpy": 140 * np.cumprod(1 + macro_r.normal(0, 0.004, n)),
                          "us10y": 4 + np.cumsum(macro_r.normal(0, 0.03, n)),
                          "vix": np.clip(18 + np.cumsum(macro_r.normal(0, 0.5, n)) * 0.1, 10, 60)}, index=days)
    return Dataset(**wide, listings=lst, fins=fin_df, margin=mg, topix=topix, macro=macro)


def prune_illiquid(ds: Dataset, min_turnover: float, start: Optional[date] = None) -> Dataset:
    """期間中に一度も「25日平均売買代金 ≥ min_turnover」にならない銘柄を落とす(#6 で必ず除外されるため)。
    全銘柄・長期間のバックテストでメモリを節約する。"""
    t25 = ds.turnover.rolling(25, min_periods=20).mean()
    if start is not None:
        t25 = t25[t25.index >= start]
    keep = [c for c in ds.codes if (t25[c] >= min_turnover).any()]
    sub = {k: getattr(ds, k)[keep] for k in ("open", "high", "low", "close", "volume", "turnover")}
    fins = ds.fins[ds.fins["code"].isin(keep)] if len(ds.fins) else ds.fins
    margin = ds.margin[ds.margin["code"].isin(keep)] if len(ds.margin) else ds.margin
    return Dataset(**sub, listings=ds.listings, fins=fins, margin=margin, topix=ds.topix, macro=ds.macro, events=ds.events,
                   supply_rel=ds.supply_rel, foreign_close=ds.foreign_close)
