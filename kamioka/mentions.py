"""上岡さんが動画で名前を挙げた銘柄を「動画の翌営業日の寄付きで買い、一定期間持つ」検証。

入力 CSV(kamioka/data/mentions.csv): date(動画の公開日), code(4桁), name, video_id, note
比べる相手: TOPIX と、オルカン連動の上場投信 2559(MAXIS 全世界株式)。どちらも同じ日に買って同じ日に売る。

出力(out フォルダ):
  mentions_report.md   言及ごとの成績の要約と、まねした場合の運用成績
  mentions_trades.csv  言及ごとの各期間のリターン
  listings.csv         銘柄一覧(コード・名前)。銘柄名の照合用
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ACWI_ETF = "2559"   # MAXIS 全世界株式(オール・カントリー)上場投信
HOLDS = {"1か月": 21, "3か月": 63, "6か月": 126, "12か月": 252}


def load_mentions(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, dtype={"code": str})
    df["code"] = df["code"].str.strip().str.zfill(4)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df.drop_duplicates(["date", "code"]).sort_values("date").reset_index(drop=True)


def _entry_index(idx: list, d: date) -> int | None:
    """公開日の翌営業日(公開日より後の最初の営業日)の位置。"""
    pos = int(np.searchsorted(np.array(idx, dtype=object), d, side="right"))
    return pos if pos < len(idx) else None


def per_mention(m: pd.DataFrame, opn: pd.DataFrame, close: pd.DataFrame, bench: dict[str, pd.Series]) -> pd.DataFrame:
    """言及ごとに、翌営業日の始値で買い、N営業日後の終値で売ったリターン(%)と、同じ期間の比較対象のリターン。"""
    idx = list(close.index)
    rows = []
    for r in m.itertuples(index=False):
        row = {"date": r.date, "code": r.code, "name": getattr(r, "name", ""), "video_id": getattr(r, "video_id", "")}
        i = _entry_index(idx, r.date)
        if r.code not in close.columns or i is None or pd.isna(opn.at[idx[i], r.code]):
            row["status"] = "価格なし"
            rows.append(row)
            continue
        row["entry_date"] = idx[i]
        buy = float(opn.at[idx[i], r.code])
        row["status"] = "ok"
        for lab, n in HOLDS.items():
            j = i + n - 1
            if j >= len(idx):
                continue
            sell = close[r.code].iloc[i:j + 1].dropna()
            if sell.empty:
                continue
            row[lab] = (float(sell.iloc[-1]) / buy - 1) * 100
            for bn, s in bench.items():
                b = s.reindex(idx).ffill()
                b0 = b.iloc[i - 1] if i > 0 else b.iloc[i]   # 寄付きで買うので前日終値を起点にする
                if pd.notna(b0) and pd.notna(b.iloc[j]):
                    row[f"{lab}_{bn}"] = (float(b.iloc[j]) / float(b0) - 1) * 100
        rows.append(row)
    return pd.DataFrame(rows)


def copy_portfolio(m: pd.DataFrame, opn: pd.DataFrame, close: pd.DataFrame, hold: int) -> pd.Series:
    """言及された銘柄を翌営業日の寄付きで買って hold 営業日持つ、を全部まねした運用(保有銘柄で等分、
    保有がない日は現金)。1日ごとのリターンをつないだ資産曲線(開始=1)。"""
    idx = list(close.index)
    ret = close.pct_change()
    first_ret = close / opn - 1          # 買った日は始値→終値
    active: dict[int, list[str]] = {}
    for r in m.itertuples(index=False):
        i = _entry_index(idx, r.date)
        if i is None or r.code not in close.columns or pd.isna(opn.at[idx[i], r.code]):
            continue
        for k in range(i, min(i + hold, len(idx))):
            active.setdefault(k, []).append((r.code, k == i))
    daily = []
    for k, d in enumerate(idx):
        pos = active.get(k, [])
        vals = [first_ret.at[d, c] if first else ret.at[d, c] for c, first in pos]
        vals = [v for v in vals if pd.notna(v)]
        daily.append(float(np.mean(vals)) if vals else 0.0)
    return pd.Series(np.cumprod(1 + np.array(daily)), index=idx)


def _annual(eq: pd.Series) -> float:
    eq = eq.dropna()
    if len(eq) < 2:
        return float("nan")
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    return ((float(eq.iloc[-1]) / float(eq.iloc[0])) ** (1 / yrs) - 1) * 100 if yrs > 0 else float("nan")


def _f(v) -> str:
    return "—" if v is None or (isinstance(v, float) and np.isnan(v)) else f"{v:+.1f}%"


def summarize(t: pd.DataFrame, curves: dict[str, pd.Series], bench: dict[str, pd.Series], m: pd.DataFrame,
              label: str = "") -> str:
    ok = t[t["status"] == "ok"]
    lines = [f"# 上岡さんが動画で挙げた銘柄を、そのとき買っていたら{': ' + label if label else ''}", "",
             f"言及 {len(t)} 件(価格あり {len(ok)} 件・{ok['code'].nunique() if len(ok) else 0} 銘柄)/ "
             f"期間 {m['date'].min()} 〜 {m['date'].max()}", "",
             "買い方: 動画公開日の翌営業日の始値で買い、決めた期間後の終値で売る(手数料・税は考えない)。",
             "比べる相手: 同じ日に TOPIX とオルカン連動の上場投信(2559 MAXIS全世界株式)を買った場合。", "",
             "## 1件ごとの成績(平均・中央値)", "",
             "| 持つ期間 | 件数 | 平均 | 中央値 | TOPIX平均 | オルカン平均 | TOPIXに勝った割合 | オルカンに勝った割合 |",
             "|---|---|---|---|---|---|---|---|"]
    for lab in HOLDS:
        if lab not in ok:
            continue
        s = ok.dropna(subset=[lab])
        if s.empty:
            continue
        tp, ac = s.get(f"{lab}_TOPIX"), s.get(f"{lab}_オルカン")
        win_t = f"{(s[lab] > tp).mean() * 100:.0f}%" if tp is not None else "—"
        win_a = f"{(s[lab] > ac).mean() * 100:.0f}%" if ac is not None and ac.notna().any() else "—"
        lines.append(f"| {lab} | {len(s)} | {_f(s[lab].mean())} | {_f(s[lab].median())} | "
                     f"{_f(tp.mean() if tp is not None else None)} | "
                     f"{_f(ac.mean() if ac is not None and ac.notna().any() else None)} | {win_t} | {win_a} |")
    lines += ["", "## 全部まねした場合の運用成績(年率)", "",
              "言及された銘柄を翌営業日に買い、期間が来たら売る。同時に持つ銘柄で資金を等分し、持つ銘柄がない日は現金。", "",
              "| 持つ期間 | まね運用 | TOPIX | オルカン(2559) | 投資していた日の割合 |", "|---|---|---|---|---|"]
    for lab, eq in curves.items():
        start = eq.index[0]
        bt = {k: _annual(v.reindex(eq.index).ffill().loc[start:]) for k, v in bench.items()}
        invested = (eq.pct_change().fillna(0) != 0).mean() * 100
        lines.append(f"| {lab} | {_f(_annual(eq))} | {_f(bt.get('TOPIX'))} | {_f(bt.get('オルカン'))} | {invested:.0f}% |")
    lines += ["", "注意: 動画で挙げた銘柄には「買いたい」「注目」「危ない」が混ざります。文字起こしから機械的に拾ったので、"
              "言及の向きは区別していません。件数が少ない期間は偶然の影響が大きくなります。"]
    best = ok.sort_values("6か月", ascending=False) if "6か月" in ok else ok
    if len(best):
        lines += ["", "## 6か月後のリターン 上位・下位", "", "| 公開日 | コード | 銘柄名 | 1か月 | 6か月 | 12か月 |", "|---|---|---|---|---|---|"]
        b6 = best.dropna(subset=["6か月"]) if "6か月" in best else best
        pick = b6 if len(b6) <= 13 else pd.concat([b6.head(8), b6.tail(5)])
        for _, d in pick.iterrows():
            lines.append(f"| {d['date']} | {d['code']} | {d['name']} | {_f(d.get('1か月', np.nan))} | {_f(d.get('6か月', np.nan))} | {_f(d.get('12か月', np.nan))} |")
    return "\n".join(lines)


SUBSETS = [("紹介した銘柄(名前の前後に「銘柄」「〜つ目」がある)", lambda m: m["p"] >= 1),
           ("話題の中心(1本の動画で2回以上出た)", lambda m: m["n"] >= 2),
           ("名前が出た銘柄すべて", lambda m: m["n"] >= 1)]


def run(mentions_path: Path, out: Path, loader, log=print) -> str:
    out.mkdir(parents=True, exist_ok=True)
    lst = loader.listings()
    lst.reset_index()[["code", "name", "sector33", "market"]].to_csv(out / "listings.csv", index=False)
    if not mentions_path.exists():
        msg = f"{mentions_path} がないので、銘柄一覧(listings.csv)だけ保存しました。"
        (out / "mentions_report.md").write_text(msg, encoding="utf-8")
        return msg
    m_all = load_mentions(mentions_path)
    for c in ("n", "p"):
        if c not in m_all:
            m_all[c] = 1
    start = m_all["date"].min() - timedelta(days=10)
    end = date.today()
    ds = loader.load(start, end, set(m_all["code"]))
    opn, close = ds.open, ds.close
    bench = {"TOPIX": ds.topix}
    etf = _bars_one(loader, ACWI_ETF, start, end)
    if len(etf):
        bench["オルカン"] = etf
    else:
        log("2559 の価格が取れなかったので、オルカンとの比較は省きます。")
    t_all = per_mention(m_all, opn, close, bench)
    t_all.to_csv(out / "mentions_trades.csv", index=False)
    parts, eqs = [], {}
    for label, cond in SUBSETS:
        mask = cond(m_all).values
        m, t = m_all[mask].reset_index(drop=True), t_all[mask].reset_index(drop=True)
        if m.empty:
            continue
        first = t["entry_date"].dropna().min() if "entry_date" in t else None
        curves = {}
        for lab, n in HOLDS.items():
            eq = copy_portfolio(m, opn, close, n)
            if first is not None and not pd.isna(first):
                eq = eq.loc[first:]
                eq = eq / eq.iloc[0]
            curves[lab] = eq
            eqs[f"{label[:6]}_{lab}"] = eq
        parts.append(summarize(t, curves, bench, m, label))
    pd.DataFrame(eqs).to_csv(out / "mentions_equity.csv")
    text = "\n\n".join(parts)
    (out / "mentions_report.md").write_text(text, encoding="utf-8")
    return text


def _bars_one(loader, code: str, start: date, end: date) -> pd.Series:
    end_tag = min(end, date.today() - timedelta(days=1)).isoformat()
    try:
        rows = loader._cached_code("bars", code, "/equities/bars/daily", f"{start}_{end_tag}",
                                   **{"from": start.isoformat(), "to": end_tag})
    except Exception:  # noqa: BLE001
        return pd.Series(dtype=float)
    s = pd.Series({pd.to_datetime(r["Date"]).date(): r.get("AdjC") for r in rows if r.get("AdjC") is not None}, dtype=float)
    return s.sort_index()
