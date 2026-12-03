"""毎日の仮想売買(ペーパートレード)。

最初に実行した日を「開始日」として設定を data/paper/config.json に固定し、以後は毎日
「開始日から最新の営業日まで」を同じ売買ルール(trader.Trader)でたどり直す。
売買ルールは先読みをしないので、たどり直しても過去の売買は変わらない。念のため、前回までに記録した
約定(fills.csv)と食い違ったら警告を出す(J-Quants の過去データが訂正された場合など)。

毎日の出力(data/paper/):
  report.md            最新の結果(推奨・明日の注文・保有・損益・TOPIX比較)
  history/日付.md      その日の結果の控え(後から書き換えない)
  fills.csv            約定の記録
  trades.csv           銘柄ごとの損益
  equity.csv           資産と TOPIX の推移
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

from . import regime as rg
from .backtest import metrics
from .dataset import Dataset
from .report import DISCLAIMER, LABELS
from .scoring import COMPONENTS, compute
from .spec import VERSIONS, Params, preset
from .trader import Result, Trader

REASON_JA = {"buy1": "1回目の打診買い", "buy2": "2回目の買い増し", "buy3": "3回目の買い増し",
             "take_profit1": "利確1段目", "take_profit2": "利確2段目", "take_profit3": "利確3段目",
             "stop_loss": "損切り", "last_third_ma25": "最終分の25日線割れ", "time_stop": "時間切れ",
             "open_at_end": "保有中"}


@dataclass
class PaperConfig:
    start: date
    version: str
    capital: float
    lot: int
    params: dict

    def to_json(self) -> str:
        return json.dumps({"start": self.start.isoformat(), "version": self.version, "capital": self.capital,
                           "lot": self.lot, "params": self.params}, ensure_ascii=False, indent=1, default=list)

    @classmethod
    def load(cls, path: Path) -> "PaperConfig":
        d = json.loads(path.read_text(encoding="utf-8"))
        return cls(date.fromisoformat(d["start"]), d["version"], float(d["capital"]), int(d["lot"]), d["params"])

    def to_params(self) -> Params:
        kw = {k: tuple(v) if isinstance(v, list) else v for k, v in self.params.items()}
        return Params(**{k: v for k, v in kw.items() if k in Params.__dataclass_fields__})


def init_config(out: Path, start: date, version: str, capital: float, lot: int,
                params: dict | None = None) -> PaperConfig:
    """params を渡すと(backtest の best_params.json など)、版の既定値の代わりにその閾値で始める。"""
    cfg = PaperConfig(start, version, capital, lot, {**preset(version).as_dict(), **(params or {})})
    out.mkdir(parents=True, exist_ok=True)
    (out / "config.json").write_text(cfg.to_json(), encoding="utf-8")
    return cfg


def run_paper(ds: Dataset, cfg: PaperConfig, out: Path) -> tuple[str, Result]:
    p = cfg.to_params()
    sc = compute(ds, p)
    last = ds.dates[-1]
    res = Trader(ds, sc, p, capital=cfg.capital, lot=cfg.lot).run(cfg.start, last)
    res.equity.attrs["capital"] = cfg.capital
    warn = _check_fills(res, out / "fills.csv", last)
    text = format_paper(ds, sc, p, cfg, res, last, warn)
    out.mkdir(parents=True, exist_ok=True)
    (out / "history").mkdir(exist_ok=True)
    (out / "report.md").write_text(text, encoding="utf-8")
    snap = out / "history" / f"{last.isoformat()}.md"
    if not snap.exists():          # その日の控えは後から書き換えない
        snap.write_text(text, encoding="utf-8")
    _fills_frame(res).to_csv(out / "fills.csv", index=False)
    res.trades_frame().to_csv(out / "trades.csv", index=False)
    t = ds.topix.reindex(res.equity.index).ffill()
    pd.DataFrame({"equity": res.equity.round(0), "cash": res.cash.round(0), "topix": t,
                  "regime": res.regime}).to_csv(out / "equity.csv")
    return text, res


def _fills_frame(res: Result) -> pd.DataFrame:
    rows = [{"date": f.date, "code": pos.code, "side": f.side, "shares": f.shares, "price": round(f.price, 2),
             "reason": f.reason} for pos in res.positions for f in pos.fills]
    df = pd.DataFrame(rows, columns=["date", "code", "side", "shares", "price", "reason"])
    return df.sort_values(["date", "code", "side"]).reset_index(drop=True) if len(df) else df


def _check_fills(res: Result, path: Path, last: date) -> str | None:
    if not path.exists():
        return None
    old = pd.read_csv(path, dtype={"code": str})
    if old.empty:
        return None
    upto = str(pd.to_datetime(old["date"]).max().date())
    new = _fills_frame(res)
    key = lambda df: set(map(tuple, df.assign(date=df["date"].astype(str))[["date", "code", "side", "shares"]]  # noqa: E731
                             .astype(str).values.tolist()))
    new_old = new[new["date"].astype(str) <= upto] if len(new) else new
    if key(old) != key(new_old):
        return ("前回までの約定記録と、今回たどり直した結果が一部食い違いました(過去データの訂正などが原因)。"
                "history/ フォルダの日付ごとの控えが当日の記録です。")
    return None


def _yen(v: float) -> str:
    return f"{v:,.0f}円"


def format_paper(ds: Dataset, sc, p: Params, cfg: PaperConfig, res: Result, d: date, warn: str | None = None,
                 top: int = 10) -> str:
    reg = str(sc.regime.at[d, "regime"])
    m = metrics(res, ds.topix)
    eq = float(res.equity.iloc[-1])
    cash = float(res.cash.iloc[-1])
    C = ds.close
    holds = [pos for pos in res.positions if pos.exit_reason == "open_at_end" and pos.shares > 0]
    trader = Trader(ds, sc, p, capital=cfg.capital, lot=cfg.lot)
    lines = [f"# 仮想売買 {d}(この日の引けまで)", "",
             f"版: {VERSIONS.get(cfg.version, cfg.version)}", f"開始日 {cfg.start} / 元手 {_yen(cfg.capital)} / 売買単位 {cfg.lot}株", ""]
    if warn:
        lines += [f"⚠ {warn}", ""]
    lines += ["## 成績", "",
              "| | 仮想売買 | TOPIX |", "|---|---|---|",
              f"| 開始からのリターン | {m.get('total_return_pct', 0):+.1f}% | {m.get('topix_return_pct', float('nan')):+.1f}% |",
              f"| 最大の下落 | {m.get('max_drawdown_pct', 0):.1f}% | {m.get('topix_max_drawdown_pct', float('nan')):.1f}% |",
              "", f"資産 {_yen(eq)}(現金 {_yen(cash)}・投資比率 {(1 - cash / eq) * 100:.0f}%)/ 相場の局面: {reg}",
              f"売買した銘柄 {m.get('positions', 0)}(うち保有中 {len(holds)})", ""]

    # 明日の注文
    lines += ["## 明日(次の営業日)の注文", ""]
    orders = []
    budget = trader._budget(eq)
    for code, score, _parts in res.pending_buys:
        px = float(C.at[d, code])
        sh = int(budget / 3 // (px * cfg.lot)) * cfg.lot
        orders.append(f"- 買い(寄付き) {code} {ds.name_of(code)}  約{sh}株(終値 {px:,.0f}円で約{_yen(sh * px)})  点数{score:.0f}")
    for code, reason in res.pending_sells.items():
        orders.append(f"- 売り(寄付き) {code} {ds.name_of(code)}  全株  理由: {REASON_JA.get(reason, reason)}")
    lines += orders or ["- なし"]
    lines += ["", "買いは現金比率(2〜3割を残す)を割る場合は見送ります。保有銘柄の買い増し・損切り・利確の値段は下の表のとおりです。",
              "寄付きの注文は翌営業日の始値で、指値・逆指値はその日の高値・安値に届いたら約定したとみなします。", ""]

    # 保有
    lines += ["## 保有銘柄", ""]
    if holds:
        lines += ["| コード | 銘柄名 | 買った日 | 株数 | 平均取得 | 終値 | 損益 | 買い増し(指値) | 損切り(逆指値) | 利確(指値) |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        total_pnl = 0.0
        for pos in sorted(holds, key=lambda x: x.opened):
            last = float(C[pos.code].loc[:d].dropna().iloc[-1])
            pnl = (last / pos.avg - 1) * 100 if pos.avg else 0
            total_pnl += pos.shares * last - pos.cost
            add = "—"
            if reg not in (rg.OVERHEAT, rg.COLLAPSE) and pos.tranches < 3 and pos.tp_done == 0:
                lvl = pos.first_price * (1 + (p.add2 if pos.tranches == 1 else p.add3))
                add = f"{lvl:,.0f}円で{pos.tranche_shares}株({pos.tranches + 1}回目)"
            stop = f"{pos.stop:,.0f}円" if p.use_stop and reg != rg.WAR else "なし(戦時)"
            tp = "—"
            if pos.tp_done < 3:
                lv = trader._tp_levels(pos, d, reg)[pos.tp_done]
                tp = f"{pos.avg * (1 + lv):,.0f}円(+{lv:.0%}・{pos.tp_done + 1}段目)"
            lines.append(f"| {pos.code} | {ds.name_of(pos.code)} | {pos.opened} | {pos.shares} | {pos.avg:,.0f} | {last:,.0f} | "
                         f"{pnl:+.1f}% | {add} | {stop} | {tp} |")
        lines += ["", f"保有中の含み損益 合計 {total_pnl:+,.0f}円"]
    else:
        lines.append("なし")
    lines.append("")

    # 今日の約定
    today = [(pos, f) for pos in res.positions for f in pos.fills if f.date == d]
    lines += [f"## {d} の約定", ""]
    lines += [f"- {'買い' if f.side == 'buy' else '売り'} {pos.code} {ds.name_of(pos.code)} {f.shares}株 @ {f.price:,.0f}円"
              f"({REASON_JA.get(f.reason, f.reason)})" for pos, f in today] or ["- なし"]
    lines.append("")

    # 推奨
    rk = sc.ranking(d, ds, limit=top)
    lines += [f"## 今日の点数上位 {top} 銘柄", ""]
    if len(rk):
        lines += ["| 順位 | コード | 銘柄名 | 業種 | 点数 | 内訳 |", "|---|---|---|---|---|---|"]
        for i, r in enumerate(rk.itertuples(index=False), 1):
            parts = " ".join(f"{LABELS[k]}{getattr(r, k):g}" for k in COMPONENTS if getattr(r, k))
            lines.append(f"| {i} | {r.code} | {r.name} | {r.sector} | {r.score:.0f} | {parts} |")
        lines += ["", "上位でも、監視リスト外・業種の上限・リスクリワード・現金比率などで注文にならない銘柄があります。"]
    else:
        lines.append("候補なし")
    lines += ["", DISCLAIMER]
    return "\n".join(lines)
