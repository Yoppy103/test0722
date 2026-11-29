"""J-Quants API V2 から全銘柄のデータを取得し、日付ごとにキャッシュして Dataset を作る。

使うエンドポイント(Standard プランで全て取得可。仕様: https://jpx-jquants.com/ja/spec/data-spec):
  /equities/master                 銘柄一覧(CoName, S33Nm, MktNm)
  /equities/bars/daily?date=       全銘柄の日足(AdjO/AdjH/AdjL/AdjC/AdjVo, Va)
  /fins/summary?date=              決算短信サマリー(Sales, OP, DivAnn, FSales, FOP, FEPS, FDivAnn, EPS, BPS)
  /markets/margin-interest?date=   信用取引週末残高(LongVol, ShrtVol)
  /indices/bars/daily/topix        TOPIX
信用評価損益率は J-Quants に無いため使わない(戦時判定は TOPIX の下落率で代用)。

1日あたり3回(日足・決算・信用残)呼ぶ。Standard は毎分120回まで。1年のバックテスト(約2年半分)で約1,900回・
約16分、8年(約10年分)で約7,500回・約1時間。取得済みの日はキャッシュから読むので2回目以降は速い。
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Optional

import pandas as pd

from .dataset import FIN_COLUMNS, Dataset, from_long_bars
from .jquants import JQuantsClient

MARKETS = ("プライム", "スタンダード", "グロース")
BY_CODE_MAX = 50  # これ以下の銘柄数なら銘柄ごとに取得する


def norm_code(code: str) -> str:
    """V2 の5桁コード('72030')→ 4桁('7203')。末尾が0でない(優先株など)は5桁のまま。"""
    code = str(code)
    return code[:4] if len(code) == 5 and code.endswith("0") else code


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class JQuantsLoader:
    def __init__(self, client: JQuantsClient | None = None, cache_dir: str = "data/jquants_cache",
                 min_interval: float = 0.55, log: Callable[[str], None] = print):
        self.client = client or JQuantsClient()
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.min_interval = min_interval  # Standard: 120回/分
        self.log = log
        self._last = 0.0

    def _get(self, path: str, **params) -> list[dict]:
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        return self.client.get_all(path, **params)

    def _cached(self, kind: str, d: date, path: str) -> list[dict]:
        f = self.cache / kind / f"{d:%Y%m%d}.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
        rows = self._get(path, date=d.isoformat())
        if d < date.today():   # 当日分は後で増えることがあるので保存しない
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows

    def listings(self) -> pd.DataFrame:
        rows = self._get("/equities/master")
        df = pd.DataFrame(rows)
        if df.empty:
            return pd.DataFrame(columns=["name", "sector33", "market"])
        df = df[df["MktNm"].astype(str).str.contains("|".join(MARKETS))]
        df = df[df["S33Nm"].astype(str) != "その他"]
        out = pd.DataFrame({"code": df["Code"].map(norm_code), "name": df["CoName"], "sector33": df["S33Nm"],
                            "market": df["MktNm"]}).drop_duplicates("code").set_index("code")
        return out

    def _cached_code(self, kind: str, code: str, path: str, tag: str, **params) -> list[dict]:
        f = self.cache / "bycode" / kind / f"{code}_{tag}.json"
        if f.exists():
            return json.loads(f.read_text(encoding="utf-8"))
        rows = self._get(path, code=code, **params)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return rows

    def load(self, start: date, end: date, codes: Optional[set] = None) -> Dataset:
        lst = self.listings()
        keep = set(lst.index) if codes is None else set(codes) & set(lst.index)
        if codes is not None and len(keep) <= BY_CODE_MAX:
            return self._load_by_code(start, end, keep, lst)
        bars, fins, margin = [], [], []
        days = [d.date() for d in pd.bdate_range(start, end)]
        for i, d in enumerate(days):
            if i % 20 == 0:
                self.log(f"取得中 {d} ({i + 1}/{len(days)})")
            b = self._cached("bars", d, "/equities/bars/daily")
            for r in b:
                c = norm_code(r.get("Code", ""))
                if c in keep and _num(r.get("AdjC")) is not None:
                    bars.append((d, c, _num(r.get("AdjO")), _num(r.get("AdjH")), _num(r.get("AdjL")), _num(r.get("AdjC")),
                                 _num(r.get("AdjVo")), _num(r.get("Va"))))
            for r in self._cached("fins", d, "/fins/summary"):
                c = norm_code(r.get("Code", ""))
                if c in keep:
                    fins.append(fin_row(r, c))
            for r in self._cached("margin", d, "/markets/margin-interest"):
                c = norm_code(r.get("Code", ""))
                if c in keep:
                    margin.append((pd.to_datetime(r["Date"]).date(), c, _num(r.get("LongVol")), _num(r.get("ShrtVol"))))
        return self._build(bars, fins, margin, lst, start, end)

    def _load_by_code(self, start: date, end: date, keep: set, lst: pd.DataFrame) -> Dataset:
        """銘柄を絞ったときは、銘柄ごとに期間をまとめて取る(1銘柄3回で済む)。"""
        bars, fins, margin = [], [], []
        end_tag = min(end, date.today() - timedelta(days=1)).isoformat()   # 当日分は保存しない
        rng_c = {"from": start.isoformat(), "to": end_tag}
        for i, c in enumerate(sorted(keep)):
            self.log(f"取得中 {c} ({i + 1}/{len(keep)})")
            for r in self._cached_code("bars", c, "/equities/bars/daily", f"{start}_{end_tag}", **rng_c):
                if _num(r.get("AdjC")) is not None:
                    bars.append((pd.to_datetime(r["Date"]).date(), c, _num(r.get("AdjO")), _num(r.get("AdjH")),
                                 _num(r.get("AdjL")), _num(r.get("AdjC")), _num(r.get("AdjVo")), _num(r.get("Va"))))
            for r in self._cached_code("fins", c, "/fins/summary", end_tag):
                if r.get("DiscDate") and pd.to_datetime(r["DiscDate"]).date() <= end:
                    fins.append(fin_row(r, c))
            for r in self._cached_code("margin", c, "/markets/margin-interest", f"{start}_{end_tag}", **rng_c):
                margin.append((pd.to_datetime(r["Date"]).date(), c, _num(r.get("LongVol")), _num(r.get("ShrtVol"))))
        return self._build(bars, fins, margin, lst, start, end)

    def _build(self, bars, fins, margin, lst, start: date, end: date) -> Dataset:
        bars_df = pd.DataFrame(bars, columns=["date", "code", "open", "high", "low", "close", "volume", "turnover"])
        fin_df = pd.DataFrame(fins, columns=FIN_COLUMNS)
        mg_df = pd.DataFrame(margin, columns=["date", "code", "long", "short"])
        topix_rows = self._get("/indices/bars/daily/topix", **{"from": start.isoformat(), "to": end.isoformat()})
        tp = pd.DataFrame(topix_rows)
        topix = pd.Series(pd.to_numeric(tp["C"], errors="coerce").values, index=pd.to_datetime(tp["Date"]).dt.date) \
            if len(tp) else pd.Series(dtype=float)
        return from_long_bars(bars_df, lst, fin_df, mg_df, topix)


def fin_row(r: dict, code: str) -> tuple:
    fy_end = r.get("CurFYEn") or None
    return (code, pd.to_datetime(r.get("DiscDate")).date(), r.get("CurPerType"),
            pd.to_datetime(fy_end).date() if fy_end else None,
            _num(r.get("Sales")), _num(r.get("OP")), _num(r.get("DivAnn")), _num(r.get("FSales")),
            _num(r.get("FOP")), _num(r.get("FEPS")), _num(r.get("FDivAnn")), _num(r.get("EPS")), _num(r.get("BPS")))


def load_macro(path: str) -> pd.DataFrame:
    """任意のマクロデータ CSV(date,usdjpy,us10y,vix のうち取得できた列)。

    無料で取れる例(FRED): DEXJPUS(ドル円)、DGS10(米10年債利回り)、VIXCLS(VIX)。
    https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXJPUS などで CSV を取得して列を揃える。
    """
    df = pd.read_csv(path, parse_dates=["date"]).set_index("date").sort_index()
    df.index = df.index.date
    return df.apply(pd.to_numeric, errors="coerce")


def load_events(path: str) -> set:
    """イベント日程 CSV(date 列。FOMC・日銀会合・米雇用統計・米CPI)。"""
    df = pd.read_csv(path, parse_dates=["date"])
    return set(df["date"].dt.date)


def lookback_start(test_start: date, years_warmup: float = 1.5) -> date:
    """200日線・52週レンジ・6か月の業種リターン・3増(前年同期比)の助走に要る開始日。"""
    return test_start - timedelta(days=int(365 * years_warmup))
