"""上岡式の仮想売買(日次・中長期)。既存 stock_predictor の「月曜買い→金曜全決済」は使わない。

1日の流れ(先読みなし):
  寄付き  前日引けで決めた注文を執行(1回目の打診買い、25日線割れ・時間切れの売り)
  ザラ場  指値の約定判定: 2・3回目の買い(#22 #23)、3段階の利確(#25〜#27 #29)、損切り(#30 #31)
          日足では高値と安値の順序が分からないため、同じ日は「買い増し → 損切り → 利確」の順に保守的に判定する
  引け    採点・局面判定 → 翌日の注文を決める(#9 #20 #21 #33〜#35 #37〜#41)

価格は分割調整済みの日足。手数料・滑りは片道 0.1% ずつ(指値の利確には滑りを付けない)。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import numpy as np
import pandas as pd

from . import regime as rg
from .dataset import Dataset
from .scoring import COMPONENTS, Scores
from .spec import Params


@dataclass
class Fill:
    date: date
    side: str      # buy / sell
    shares: int
    price: float
    reason: str


@dataclass
class Position:
    code: str
    sector: str
    opened: date
    open_idx: int
    entry_regime: str
    score: float
    parts: dict
    first_price: float = 0.0
    shares: int = 0
    cost: float = 0.0            # 取得額の合計(手数料込み)
    tranche_shares: int = 0
    tranches: int = 0            # 買った回数(1〜3)
    tp_done: int = 0             # 済んだ利確段数(0〜3)
    initial_shares: int = 0      # 利確の1/3を決める基準
    stop: float = 0.0            # 約定時に固定(#24)
    fills: list = field(default_factory=list)
    realized: float = 0.0        # 売却額の合計(手数料控除後)
    invested: float = 0.0        # 買付額の合計(手数料込み)
    closed: Optional[date] = None
    exit_reason: Optional[str] = None

    @property
    def avg(self) -> float:
        return self.cost / self.shares if self.shares else 0.0

    @property
    def war(self) -> bool:
        return self.entry_regime == rg.WAR


@dataclass
class Result:
    equity: pd.Series
    positions: list[Position]
    regime: pd.Series
    skipped_lot: int
    params: Params
    cash: pd.Series | None = None
    pending_buys: list = field(default_factory=list)    # 最終日の引けで決めた翌営業日の注文(仮想売買で使う)
    pending_sells: dict = field(default_factory=dict)

    def trades_frame(self) -> pd.DataFrame:
        rows = []
        for p in self.positions:
            pnl = p.realized - p.invested
            rows.append({
                "code": p.code, "sector": p.sector, "opened": p.opened, "closed": p.closed,
                "entry_regime": p.entry_regime, "score": p.score, "tranches": p.tranches, "tp_done": p.tp_done,
                "invested": round(p.invested), "pnl": round(pnl), "return_pct": round(pnl / p.invested * 100, 2) if p.invested else None,
                "exit_reason": p.exit_reason, **{f"pt_{k}": p.parts.get(k) for k in COMPONENTS},
            })
        return pd.DataFrame(rows)


class Trader:
    def __init__(self, ds: Dataset, scores: Scores, p: Params, capital: float = 10_000_000, lot: int = 100,
                 fee: float = 0.001, slip: float = 0.001):
        self.ds, self.sc, self.p = ds, scores, p
        self.capital, self.lot, self.fee, self.slip = capital, lot, fee, slip

    # ---------- 補助
    def _tp_levels(self, pos: Position, d: date, regime: str) -> list[float]:
        lv = list(self.p.tp_war if pos.war else self.p.tp_normal)
        if (d.month in (1, 2) or regime == rg.OVERHEAT) and not pos.war:   # #29 #37 1段目の前倒し
            lv[0] = min(lv[0], self.p.tp1_early)
        return lv

    def risk_reward(self, price: float, hi52: float, war: bool) -> float:
        """#20 (利確価格−買値)÷(買値−損切り価格) ≥ 2 のときだけ買う。

        3回とも買った場合の平均取得単価を「買値」とし(利確・損切りも平均取得単価が基準のため)、
        利確価格は平均の目標(平時+50%/戦時+100%)と52週高値の低い方とする [仮説]。
        """
        p = self.p
        avg = price * (1 + (1 + p.add2) + (1 + p.add3)) / 3
        stop = price * (1 + p.add3) * (1 + p.stop_from_add3)
        target = avg * (1 + (p.tp_war[1] if war else p.tp_normal[1]))
        if hi52 == hi52:
            target = min(target, hi52)
        return (target - avg) / max(avg - stop, 1e-9)

    def _budget(self, equity: float) -> float:
        """#34 #35 1銘柄の予算。3回とも買って損切りになったときの損失が資金の1%以内になる額と5%の小さい方。"""
        p = self.p
        avg = (1 + (1 + p.add2) + (1 + p.add3)) / 3
        stop = (1 + p.add3) * (1 + p.stop_from_add3)
        loss_frac = max(1 - stop / avg, 1e-6)
        return equity * min(p.max_position, p.max_trade_loss / loss_frac)

    # ---------- 本体
    def run(self, start: date, end: date) -> Result:
        ds, sc, p = self.ds, self.sc, self.p
        dates = [d for d in ds.dates if start <= d <= end]
        all_idx = {d: i for i, d in enumerate(ds.dates)}
        regime = sc.regime["regime"]
        O, H, L, C = ds.open, ds.high, ds.low, ds.close
        sma25, sma200, hi52 = sc.features["sma25"], sc.features["sma200"], sc.features["hi52"]
        cash = self.capital
        open_pos: dict[str, Position] = {}
        done: list[Position] = []
        pending_buys: list[tuple[str, float, dict]] = []
        pending_sells: dict[str, str] = {}
        equity_curve, cash_curve = {}, {}
        skipped_lot = 0
        watch = self._watchlists(dates) if p.use_watchlist else None
        prev_regime = None

        def buy(pos: Position, d, px, shares, reason):
            nonlocal cash
            amt = px * shares * (1 + self.fee)
            cash -= amt
            pos.shares += shares
            pos.cost += amt
            pos.invested += amt
            pos.fills.append(Fill(d, "buy", shares, px, reason))

        def sell(pos: Position, d, px, shares, reason):
            nonlocal cash
            shares = min(shares, pos.shares)
            amt = px * shares * (1 - self.fee)
            cash += amt
            pos.cost -= pos.avg * shares
            pos.shares -= shares
            pos.realized += amt
            pos.fills.append(Fill(d, "sell", shares, px, reason))
            if pos.shares == 0:
                pos.closed, pos.exit_reason = d, reason
                done.append(open_pos.pop(pos.code))

        for d in dates:
            reg_prev = prev_regime or regime.get(d, rg.NORMAL)   # 前日引けの局面(ザラ場判定に使う)
            # --- 寄付き: 売り → 買い
            for code, reason in list(pending_sells.items()):
                pos = open_pos.get(code)
                o = O.at[d, code]
                if pos and o == o:
                    sell(pos, d, o * (1 - self.slip), pos.shares, reason)
            pending_sells.clear()
            for code, score, parts in pending_buys:
                o = O.at[d, code]
                if o != o or code in open_pos:
                    continue
                equity = cash + sum(ps.shares * _last(C, d, ps.code) for ps in open_pos.values())
                px = o * (1 + self.slip)
                tranche_budget = self._budget(equity) / 3
                if reg_prev == rg.WAR:   # 暴落時は集中して買う [仮説](既定は1倍)
                    tranche_budget *= p.war_budget_mult
                shares = int(tranche_budget // (px * self.lot)) * self.lot
                if shares == 0:
                    skipped_lot += 1
                    continue
                reserve = 0.0 if reg_prev == rg.WAR else equity * (p.cash_min_overheat if reg_prev == rg.OVERHEAT else p.cash_min)
                if cash - px * shares * (1 + self.fee) < reserve:   # #33 現金2〜3割(戦時は現金で買う #40)
                    continue
                pos = Position(code, ds.sector_of(code), d, all_idx[d], reg_prev, score, parts)
                pos.first_price = px
                pos.tranche_shares = shares
                pos.initial_shares = shares * 3
                pos.stop = px * (1 + p.add3) * (1 + p.stop_from_add3)   # #24 #30 約定時に固定
                buy(pos, d, px, shares, "buy1")
                pos.tranches = 1
                open_pos[code] = pos
            pending_buys.clear()

            # --- ザラ場: 買い増し → 損切り → 利確
            for code, pos in list(open_pos.items()):
                o, h, l = O.at[d, code], H.at[d, code], L.at[d, code]
                if o != o:
                    continue
                if pos.opened != d and reg_prev not in (rg.OVERHEAT, rg.COLLAPSE) and pos.tranches < 3 and pos.tp_done == 0:
                    lvl = pos.first_price * (1 + (p.add2 if pos.tranches == 1 else p.add3))
                    if reg_prev == rg.CORRECTION:   # #39 調整局面は200日線付近で2・3回目を優先
                        m200 = sma200.at[d, code]
                        if m200 == m200 and m200 * (1 + p.near_ma200) < pos.first_price:
                            lvl = max(lvl, m200 * (1 + p.near_ma200))
                    if l <= lvl:
                        px = min(o, lvl)
                        amt = px * pos.tranche_shares * (1 + self.fee)
                        if cash >= amt:   # 2・3回目は現金の余裕分を使ってよい(#33 の目的)
                            buy(pos, d, px, pos.tranche_shares, f"buy{pos.tranches + 1}")
                            pos.tranches += 1
                if p.use_stop and reg_prev != rg.WAR and l <= pos.stop:   # #31 戦時は損切りしない
                    sell(pos, d, min(o, pos.stop) * (1 - self.slip), pos.shares, "stop_loss")
                    continue
                levels = self._tp_levels(pos, d, reg_prev)
                while pos.tp_done < 3 and code in open_pos:
                    target = pos.avg * (1 + levels[pos.tp_done])
                    if h < target:
                        break
                    px = max(o, target)
                    n = pos.shares if pos.tp_done == 2 else min(pos.shares, max(self.lot, _round_lot(pos.shares / (3 - pos.tp_done), self.lot)))
                    pos.tp_done += 1
                    sell(pos, d, px, n, f"take_profit{pos.tp_done}")

            # --- 引け: 売りシグナル
            reg = regime.get(d, rg.NORMAL)
            i = all_idx[d]
            for code, pos in open_pos.items():
                c = C.at[d, code]
                if c != c:
                    continue
                if pos.tp_done >= 2 and c < sma25.at[d, code]:      # #28 最終分の25日線割れ
                    pending_sells[code] = "last_third_ma25"
                elif i - pos.open_idx >= p.time_stop_days and c < pos.avg * (1 + p.time_stop_gain):   # #32
                    pending_sells[code] = "time_stop"

            # --- 引け: 新規候補(翌日寄付きで1回目)
            if reg != rg.COLLAPSE and not self._event_tomorrow(d):     # #41 #21
                row = sc.total.loc[d]
                cands = row[row >= p.min_score].sort_values(ascending=False)
                accepted = 0
                n_open = len(open_pos)
                sect_amt: dict[str, float] = {}
                equity = cash + sum(ps.shares * _last(C, d, ps.code) for ps in open_pos.values())
                for ps in open_pos.values():
                    amt = ps.shares * _last(C, d, ps.code) if p.sector_by_value else self._budget(equity)
                    sect_amt[ps.sector] = sect_amt.get(ps.sector, 0.0) + amt
                for code, score in cands.items():
                    if n_open >= p.max_positions:                         # #34
                        break
                    if code in open_pos or code in pending_sells:
                        continue
                    if watch is not None and code not in watch.get(d, ()):  # #4
                        continue
                    sector = ds.sector_of(code)
                    if sect_amt.get(sector, 0.0) + self._budget(equity) > equity * p.max_sector:
                        continue
                    if self.risk_reward(C.at[d, code], hi52.at[d, code], reg == rg.WAR) < p.min_rr:   # #20
                        continue
                    parts = {k: _num(sc.parts[k].at[d, code]) for k in COMPONENTS if k in sc.parts}
                    if p.top_n_daily and accepted >= p.top_n_daily:
                        break
                    pending_buys.append((code, float(score), parts))
                    accepted += 1
                    sect_amt[sector] = sect_amt.get(sector, 0.0) + self._budget(equity)
                    n_open += 1

            equity_curve[d] = cash + sum(ps.shares * _last(C, d, ps.code) for ps in open_pos.values())
            cash_curve[d] = cash
            prev_regime = reg

        # 期末: 保有は時価評価(売却したことにはしない)
        last = dates[-1] if dates else end
        for pos in open_pos.values():
            pos.realized += pos.shares * _last(C, last, pos.code) * (1 - self.fee)
            pos.exit_reason = "open_at_end"
        return Result(pd.Series(equity_curve), done + list(open_pos.values()),
                      regime.reindex(dates), skipped_lot, p, cash=pd.Series(cash_curve),
                      pending_buys=list(pending_buys), pending_sells=dict(pending_sells))

    def _event_tomorrow(self, d: date) -> bool:
        if not self.ds.events:
            return False
        nxt = self.ds.dates.index(d) + 1 if d in self.ds.dates else None
        if nxt is None or nxt >= len(self.ds.dates):
            return False
        return self.ds.dates[nxt] in self.ds.events or any(d < e <= self.ds.dates[nxt] for e in self.ds.events)

    def _watchlists(self, dates: list[date]) -> dict:
        """#4 四半期の初日に、銘柄区分(3増・割安・業種)とトレンドの点が高い順に上位N銘柄を監視リストにする [仮説]。"""
        sc, p = self.sc, self.p
        quality = sc.parts["K3"].fillna(0) + sc.parts["V"].fillna(0) + sc.parts["Isector"].fillna(0) + sc.parts["T200"].fillna(0)
        ok = ~(sc.excluded["turnover"].fillna(True) | sc.excluded["listed"].fillna(True) | sc.excluded["k3"].fillna(True)
               | sc.excluded["slope200"].fillna(True))
        out, current, q = {}, set(), None
        for d in dates:
            key = (d.year, (d.month - 1) // 3)
            if key != q:
                row = quality.loc[d].where(ok.loc[d]).dropna()
                current = set(row.sort_values(ascending=False).head(p.watchlist_size).index)
                q = key
            out[d] = current
        return out


def _last(C: pd.DataFrame, d, code) -> float:
    v = C.at[d, code]
    if v == v:
        return float(v)
    s = C[code].loc[:d].dropna()
    return float(s.iloc[-1]) if len(s) else 0.0


def _round_lot(x: float, lot: int) -> int:
    return int(math.floor(x / lot)) * lot


def _num(v):
    return None if pd.isna(v) else round(float(v), 2)
