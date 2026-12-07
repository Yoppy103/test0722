"""サプライチェーン連動 [仮説]: 大口顧客に良い知らせが出たら、その仕入先(日本株)に加点する。

取引先の表(kamioka/data/supply_chain.csv):
  supplier_code, supplier_name, customer, customer_name, weight, note
  customer は日本株なら4桁コード、海外なら yfinance のティッカー(TSM, NVDA, 005930.KS など)。
  weight は依存度の目安(1.0 = 主要販売先、0.5 = 重要だが比率は小さい)。
  試作の表は AI が公開情報の知識から作ったもので、有価証券報告書での裏取りはまだ。

きっかけ(顧客側の良い知らせ):
  国内の顧客  rev  会社予想(営業利益)の上方修正 +5%以上(J-Quants の決算短信)
              earn 決算発表の翌営業日に、顧客の株価が TOPIX より +3%以上強かった(好決算への市場の評価)
  海外の顧客  jump 1日で株価が指数(米国は S&P500、韓国は KOSPI)より +5%以上強かった(決算などの好材料)

先読みしない: 国内は開示の翌営業日(earn は反応を確かめた日)の引けから、海外は現地の日付の翌日(東京)の引けから使う。
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd

REL_PATH = Path(__file__).parent / "data" / "supply_chain.csv"
KIND_LABEL = {"rev": "国内顧客の上方修正", "earn": "国内顧客の好決算(翌日の株価)", "jump": "海外顧客の好材料(株価の急伸)"}


def load_relations(path: Path | str = REL_PATH) -> pd.DataFrame:
    df = pd.read_csv(path, dtype={"supplier_code": str, "customer": str})
    df["supplier_code"] = df["supplier_code"].str.strip().str.zfill(4)
    df["customer"] = df["customer"].str.strip()
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce").fillna(1.0)
    return df


def is_domestic(customer: str) -> bool:
    return customer.isdigit() and len(customer) == 4


def bench_of(ticker: str) -> str:
    return "^KS11" if ticker.endswith(".KS") else "^GSPC"


def foreign_tickers(rel: pd.DataFrame) -> list[str]:
    t = sorted({c for c in rel["customer"] if not is_domestic(c)})
    return t + sorted({bench_of(x) for x in t})


def fetch_foreign(tickers: list[str], start, end, cache: Path | str = "data/supply_cache/foreign.csv",
                  log: Callable[[str], None] = print) -> pd.DataFrame:
    """海外の顧客と指数の終値(index=現地の日付)。yfinance で取得し、CSV にキャッシュする。取れなければ空。"""
    cache = Path(cache)
    if cache.exists():
        df = pd.read_csv(cache, index_col=0, parse_dates=True)
        if set(tickers) <= set(df.columns) and df.index.min() <= pd.Timestamp(start) + pd.Timedelta(days=7) \
                and df.index.max() >= pd.Timestamp(end) - pd.Timedelta(days=5):
            df.index = df.index.date
            return df
    close = _yfinance(tickers, start, end, log)
    missing = [t for t in tickers if close.empty or t not in close.columns or close[t].notna().sum() == 0]
    if missing:
        st = _stooq(missing, start, end, log)
        if not st.empty:
            close = st if close.empty else close.dropna(axis=1, how="all").join(st, how="outer", rsuffix="_stooq")
    if close.empty:
        log("海外の株価を取得できませんでした。海外の顧客は使いません。")
        return pd.DataFrame()
    missing = [t for t in tickers if t not in close.columns or close[t].notna().sum() == 0]
    if missing:
        log(f"取得できなかった海外ティッカー: {', '.join(missing)}")
    cache.parent.mkdir(parents=True, exist_ok=True)
    close.to_csv(cache)
    close.index = pd.to_datetime(close.index).date
    return close


STOOQ = {"^GSPC": "^spx"}   # 米国株は「ティッカー.us」。韓国株は stooq に無い


def _stooq(tickers: list[str], start, end, log) -> pd.DataFrame:
    """yfinance で取れなかった米国株を stooq の CSV で補う。"""
    import io

    import requests
    out = {}
    for t in tickers:
        if t.endswith(".KS") or t == "^KS11":
            continue
        sym = STOOQ.get(t, f"{t.lower()}.us")
        url = f"https://stooq.com/q/d/l/?s={sym}&d1={pd.Timestamp(start):%Y%m%d}&d2={pd.Timestamp(end):%Y%m%d}&i=d"
        try:
            df = pd.read_csv(io.StringIO(requests.get(url, timeout=30).text), parse_dates=["Date"])
            out[t] = df.set_index("Date")["Close"]
        except Exception as e:  # noqa: BLE001
            log(f"stooq からも取れませんでした: {t}({e})")
    return pd.DataFrame(out)


def _yfinance(tickers: list[str], start, end, log) -> pd.DataFrame:
    try:
        import yfinance as yf
        raw = yf.download(tickers, start=str(start), end=str(pd.Timestamp(end) + pd.Timedelta(days=1))[:10],
                          auto_adjust=True, progress=False, threads=False)
        close = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].rename(columns={"Close": tickers[0]})
        close.index = pd.to_datetime(close.index).tz_localize(None) if getattr(close.index, "tz", None) else pd.to_datetime(close.index)
        return close.dropna(how="all")
    except Exception as e:  # noqa: BLE001  ネットワークや yfinance の不具合では海外分を使わないだけにする
        log(f"yfinance で海外の株価を取得できませんでした({e})")
        return pd.DataFrame()


def _next_trading(idx: pd.Index, d, inclusive: bool = False) -> Optional[int]:
    i = idx.searchsorted(d, side="left" if inclusive else "right")
    return int(i) if i < len(idx) else None


def domestic_triggers(ds, rel: pd.DataFrame, rev_min: float, earn_jump: float) -> pd.DataFrame:
    """国内の顧客の良い知らせ。列: eff(この日の引けから使える), customer, kind, value"""
    from .scoring import fundamentals_events
    custs = {c for c in rel["customer"] if is_domestic(c)}
    if ds.fins is None or ds.fins.empty or not custs:
        return pd.DataFrame(columns=["eff", "customer", "kind", "value"])
    idx = pd.Index(ds.dates)
    rows = []
    fins = ds.fins[ds.fins["code"].isin(custs)]
    ev, _, _ = fundamentals_events(fins)
    for r in ev.dropna(subset=["rev"]).itertuples(index=False):
        if r.rev >= rev_min:
            i = _next_trading(idx, r.disc_date)
            if i is not None:
                rows.append((idx[i], r.code, "rev", float(r.rev)))
    tp = ds.topix.reindex(idx).ffill()
    for code, g in fins.groupby("code"):
        if code not in ds.close.columns:
            continue
        c = ds.close[code]
        for d in sorted(set(g["disc_date"])):
            i0 = idx.searchsorted(d, side="right") - 1   # 開示日(以前)の最後の営業日の終値
            i1 = i0 + 1                                   # 翌営業日の終値で反応を見る
            if i0 < 0 or i1 >= len(idx) or pd.isna(c.iloc[i0]) or pd.isna(c.iloc[i1]):
                continue
            ex = (c.iloc[i1] / c.iloc[i0] - 1) - (tp.iloc[i1] / tp.iloc[i0] - 1)
            if ex >= earn_jump:
                rows.append((idx[i1], code, "earn", float(ex)))
    return pd.DataFrame(rows, columns=["eff", "customer", "kind", "value"])


def foreign_triggers(ds, rel: pd.DataFrame, foreign: Optional[pd.DataFrame], jump: float) -> pd.DataFrame:
    """海外の顧客の株価急伸(指数比)。現地の日付 D の終値は、東京の D の翌営業日の引けまでに分かる。"""
    if foreign is None or foreign.empty:
        return pd.DataFrame(columns=["eff", "customer", "kind", "value"])
    idx = pd.Index(ds.dates)
    rows = []
    for t in {c for c in rel["customer"] if not is_domestic(c)}:
        b = bench_of(t)
        if t not in foreign.columns or b not in foreign.columns:
            continue
        s = foreign[[t, b]].dropna()
        ex = s[t].pct_change() - s[b].pct_change()
        for d, v in ex[ex >= jump].items():
            i = _next_trading(idx, d)
            if i is not None:
                rows.append((idx[i], t, "jump", float(v)))
    return pd.DataFrame(rows, columns=["eff", "customer", "kind", "value"])


def supplier_events(ds, p) -> pd.DataFrame:
    """仕入先ごとの加点のきっかけ。列: eff, supplier, customer, kind, value, weight"""
    rel = getattr(ds, "supply_rel", None)
    if rel is None or rel.empty:
        return pd.DataFrame(columns=["eff", "supplier", "customer", "kind", "value", "weight"])
    trig = pd.concat([domestic_triggers(ds, rel, p.rev_min, p.supply_earn_jump),
                      foreign_triggers(ds, rel, getattr(ds, "foreign_close", None), p.supply_jump)], ignore_index=True)
    if trig.empty:
        return pd.DataFrame(columns=["eff", "supplier", "customer", "kind", "value", "weight"])
    m = trig.merge(rel[["supplier_code", "customer", "weight"]], on="customer")
    m = m.rename(columns={"supplier_code": "supplier"})
    m = m[m["supplier"].isin(ds.close.columns)]
    return m[["eff", "supplier", "customer", "kind", "value", "weight"]].sort_values("eff").reset_index(drop=True)


def panel(events: pd.DataFrame, dates, codes, days: int) -> pd.DataFrame:
    """きっかけの日から days 営業日のあいだ、その仕入先に weight(重なれば大きい方)を立てる。"""
    out = np.zeros((len(dates), len(codes)), dtype="float32")
    if events is None or events.empty:
        return pd.DataFrame(out, index=dates, columns=codes)
    idx, col = pd.Index(dates), {c: j for j, c in enumerate(codes)}
    for r in events.itertuples(index=False):
        j = col.get(r.supplier)
        i = idx.searchsorted(r.eff)
        if j is None or i >= len(idx):
            continue
        seg = out[i:i + days, j]
        np.maximum(seg, r.weight, out=seg)
    return pd.DataFrame(out, index=dates, columns=codes)


# ---------------------------------------------------------------- イベント・スタディ

HORIZONS = {"1週": 5, "1か月": 20, "3か月": 60}


def event_study(ds, events: pd.DataFrame, start=None, end=None, cooldown: int = 20,
                tradable: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """きっかけの翌営業日の寄付きで仕入先を買い、N営業日後の引けで売ったときの TOPIX 超過リターン。

    同じ仕入先のきっかけが cooldown 営業日以内に続いたら、最初の1回だけ数える(重複を避ける)。
    比較のため、同じ銘柄・同じ期間の「いつ買っても」の平均超過リターンも出す(銘柄の地力を差し引く)。
    tradable を渡すと、その日に除外条件に当たっていなかったか(=ルール上買えたか)も記録する。
    """
    idx = pd.Index(ds.dates)
    tp = ds.topix.reindex(idx).ffill()
    rows, last = [], {}
    for r in events.itertuples(index=False):
        if (start and r.eff < start) or (end and r.eff > end):
            continue
        i = idx.searchsorted(r.eff)
        if i + 1 >= len(idx):
            continue
        if r.supplier in last and i - last[r.supplier] < cooldown:
            continue
        last[r.supplier] = i
        o, c = ds.open[r.supplier], ds.close[r.supplier]
        buy = o.iloc[i + 1]
        if pd.isna(buy) or buy <= 0:
            continue
        row = {"eff": r.eff, "supplier": r.supplier, "name": ds.name_of(r.supplier), "customer": r.customer,
               "kind": r.kind, "trigger_value": r.value, "weight": r.weight}
        if tradable is not None and r.supplier in tradable.columns:
            row["tradable"] = bool(tradable.iat[i, tradable.columns.get_loc(r.supplier)])
        for lab, n in HORIZONS.items():
            j = i + n
            if j >= len(idx) or pd.isna(c.iloc[j]):
                continue
            ret = c.iloc[j] / buy - 1
            tret = tp.iloc[j] / tp.iloc[i] - 1
            row[lab] = (ret - tret) * 100
            row[f"{lab}_base"] = _base_excess(o, c, tp, n, start, end, idx) * 100
        rows.append(row)
    return pd.DataFrame(rows)


_BASE_CACHE: dict = {}


def _base_excess(o: pd.Series, c: pd.Series, tp: pd.Series, n: int, start, end, idx) -> float:
    key = (o.name, n, start, end)
    if key not in _BASE_CACHE:
        buy = o.shift(-1)
        sell = c.shift(-n)
        ex = (sell / buy - 1) - (tp.shift(-n) / tp - 1)
        m = pd.Series(True, index=idx)
        if start:
            m &= idx >= start
        if end:
            m &= idx <= end
        _BASE_CACHE[key] = float(ex[m.values].mean())
    return _BASE_CACHE[key]


def summarize(es: pd.DataFrame, by: Optional[str] = None) -> pd.DataFrame:
    """平均の超過リターン、銘柄の地力を引いた上乗せ、勝率(TOPIXに勝った割合)、t値。"""
    if es.empty:
        return pd.DataFrame()
    groups = [("すべて", es)] if by is None else [(k, g) for k, g in es.groupby(by)]
    out = []
    for name, g in groups:
        rec = {"区分": KIND_LABEL.get(name, name), "件数": len(g)}
        for lab in HORIZONS:
            if lab not in g:
                continue
            x = g[lab].dropna()
            if x.empty:
                continue
            lift = (g[lab] - g[f"{lab}_base"]).dropna()
            rec[f"{lab} 超過平均%"] = round(x.mean(), 2)
            rec[f"{lab} 上乗せ%"] = round(lift.mean(), 2)
            rec[f"{lab} 勝率%"] = round((x > 0).mean() * 100, 0)
            rec[f"{lab} t値"] = round(lift.mean() / (lift.std(ddof=1) / np.sqrt(len(lift))), 2) if len(lift) > 2 and lift.std() > 0 else np.nan
        out.append(rec)
    return pd.DataFrame(out)


def write_study(ds, p, out_dir: Path | str, train: tuple, test: tuple, tradable: Optional[pd.DataFrame] = None) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    ev = supplier_events(ds, p)
    ev.to_csv(out / "supply_events.csv", index=False)
    es = event_study(ds, ev, train[0], test[1], tradable=tradable)
    if not es.empty:
        es["区分"] = np.where(es["eff"] >= test[0], "検証", "調整")
    es.to_csv(out / "supply_event_returns.csv", index=False)

    def tbl(df):
        if df is None or df.empty:
            return "—"
        try:
            return df.to_markdown(index=False)
        except ImportError:
            return df.to_string(index=False)

    rel = ds.supply_rel
    n_dom = rel["customer"].map(is_domestic).sum()
    fc = getattr(ds, "foreign_close", None)
    md = ["# サプライチェーン連動の検証(イベント・スタディ)", "",
          f"期間 {train[0]}〜{test[1]}(調整 {train[0]}〜{train[1]} / 検証 {test[0]}〜{test[1]})", "",
          f"取引先の表: {len(rel)} 件(仕入先 {rel['supplier_code'].nunique()} 社、顧客 {rel['customer'].nunique()} 社。"
          f"うち国内の顧客との組 {n_dom} 件)。海外の株価: {'取得済み' if fc is not None and not fc.empty else '取得できず(海外の顧客は未使用)'}", "",
          "きっかけの翌営業日の寄付きで仕入先を買い、1週・1か月・3か月後の引けで売ったときの TOPIX 超過リターンです。",
          "「上乗せ」は、同じ銘柄を同じ期間にいつ買ったかの平均を差し引いた値で、きっかけそのものの効き目です。",
          "t値が 2 を超えると、偶然では説明しにくい差です。同じ仕入先のきっかけが20営業日以内に続いたら最初の1回だけ数えます。", "",
          "## 全期間", "", tbl(summarize(es)), "",
          "## きっかけの種類別", "", tbl(summarize(es, "kind")), "",
          "## 調整期間と検証期間", "", tbl(summarize(es, "区分")) if not es.empty else "—", ""]
    if not es.empty and "tradable" in es:
        md += ["## ルール上買えた銘柄だけ(除外条件に当たっていない日)", "",
               tbl(summarize(es[es["tradable"] == True])), ""]  # noqa: E712
    if not es.empty:
        top = es.groupby(["supplier", "name"])["1か月"].agg(["count", "mean"]).round(2).sort_values("mean", ascending=False)
        top = top.reset_index().rename(columns={"supplier": "コード", "name": "銘柄", "count": "件数", "mean": "1か月 超過平均%"})
        md += ["## 仕入先ごと(1か月)", "", tbl(top), ""]
    md += ["## 注意", "",
           "- 取引先の表は AI が公開情報の知識から作った試作です(有価証券報告書での裏取りは未実施)。",
           "- 今の取引関係を過去にもあてはめています。関係が変わった銘柄では結果がずれます。",
           "- 上場廃止になった仕入先は J-Quants の銘柄一覧に無いため入っていません。",
           ""]
    path = out / "supply_report.md"
    path.write_text("\n".join(md), encoding="utf-8")
    return path
