"""地合いの局面判定(ルール #37〜#42)。TOPIX(と任意でVIX)から日ごとに局面を決める。

局面と M(相場の局面)の点:
  過熱 0 / 平時 8 / 調整(2段下げ) 12 / 戦時 15 / 崩壊(3段下げ) 5

信用評価損益率は J-Quants に無いため、戦時は「TOPIXが直近1年の高値から −15% 以下」で代用する(#40)。
判定はその日の引け値まで使う。翌営業日の売買に使うので先読みにはならない。
"""
from __future__ import annotations

import pandas as pd

from stock_predictor import indicators as ind

from .spec import Params

OVERHEAT, NORMAL, CORRECTION, WAR, COLLAPSE = "過熱", "平時", "調整", "戦時", "崩壊"
M_POINTS = {OVERHEAT: 0, NORMAL: 8, CORRECTION: 12, WAR: 15, COLLAPSE: 5}


def classify(topix: pd.Series, p: Params, vix: pd.Series | None = None, mode: str = "full") -> pd.DataFrame:
    """index=date の DataFrame(regime, m_points, dev200, drawdown, two_step, three_step)。

    mode: "none"(局面判定なし: 常に平時) / "trend"(指数トレンドのみ) / "full"(VIXがあれば補助に使う)
    """
    t = topix.astype(float).sort_index()
    sma200 = ind.sma(t, 200)
    sma260 = ind.sma(t, 260)  # 52週線
    slope200 = sma200 / sma200.shift(20) - 1
    dev200 = t / sma200 - 1
    high250 = t.rolling(250, min_periods=60).max()
    drawdown = t / high250 - 1
    # 前回安値: 20〜120営業日前の最安値。これを割ったら「2段下げ」[仮説]
    prior_low = t.shift(20).rolling(100, min_periods=40).min()
    two_step = t < prior_low
    # 3段下げ: 2段下げ中にさらに52週線も割り、20営業日の安値を更新 [仮説]
    new_low20 = t <= t.rolling(20, min_periods=5).min()
    three_step = two_step & (t < sma260) & new_low20 & (slope200 < 0)
    war = drawdown <= p.war_drawdown
    if mode == "full" and vix is not None and len(vix):
        v = vix.reindex(t.index).ffill()
        war = war | ((v >= p.vix_war) & (t < sma200))

    regime = pd.Series(NORMAL, index=t.index)
    if mode != "none":
        regime[(dev200 > p.overheat_dev200)] = OVERHEAT
        regime[two_step & (slope200 >= 0)] = CORRECTION
        regime[war] = WAR
        regime[three_step] = COLLAPSE  # 3段下げは戦時より優先(シナリオ変更)
        # 崩壊は「改善を待つ」: 3段下げの後、TOPIXが5日線を上回るまで崩壊を続ける
        sma5 = ind.sma(t, 5)
        state = None
        for i, d in enumerate(t.index):
            if regime.iat[i] == COLLAPSE:
                state = COLLAPSE
            elif state == COLLAPSE:
                if t.iat[i] > sma5.iat[i]:
                    state = None
                else:
                    regime.iat[i] = COLLAPSE
    out = pd.DataFrame({"regime": regime, "dev200": dev200, "drawdown": drawdown,
                        "two_step": two_step, "three_step": three_step})
    out["m_points"] = out["regime"].map(M_POINTS).astype(float)
    return out
