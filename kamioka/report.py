"""採点結果とバックテスト結果の表示・保存。"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from .backtest import Report
from .scoring import COMPONENTS
from .spec import HONIN, HONIN_KASETSU, KASETSU, RULES, rules_table

LABELS = {"P52w": "底値圏", "M": "局面", "R": "反転", "Sseason": "季節", "G25": "25日乖離", "B": "ボリンジャー",
          "T200": "200日線", "Cmargin": "信用倍率", "K3": "3増", "V": "割安", "Isector": "業種", "Rev": "上方修正", "Brk": "うねり転換", "Sc": "取引先"}

DISCLAIMER = "※ 研究・検証用です。投資助言ではありません。閾値の多くはAIの仮説で、バックテストで調整する前提です。"


def format_ranking(df: pd.DataFrame, regime: str) -> str:
    lines = [f"相場の局面: {regime}", ""]
    if df.empty:
        return "\n".join(lines + ["候補なし", DISCLAIMER])
    head = f"{'順位':>3} {'コード':<6}{'銘柄名':<14}{'業種':<10}{'点数':>5} {'タ':>4}{'テ':>4}{'銘':>4}  内訳"
    lines.append(head)
    for i, r in enumerate(df.itertuples(index=False), 1):
        parts = " ".join(f"{LABELS[k]}{getattr(r, k):g}" for k in COMPONENTS if getattr(r, k))
        flag = []
        if r.below_ma75:
            flag.append("75日線割れ(#15)")
        if r.sharp_drop:
            flag.append("急落(#19)")
        if r.excluded:
            flag.append("除外: " + r.excluded)
        lines.append(f"{i:>3} {r.code:<6}{str(r.name)[:12]:<14}{str(r.sector)[:8]:<10}{r.score:>5.1f} "
                     f"{r.timing:>4.0f}{r.technical:>4.0f}{r.stock:>4.0f}  {parts}" + (f"  [{' / '.join(flag)}]" if flag else ""))
    lines += ["", "タ=タイミング(50) テ=テクニカル(30) 銘=銘柄(20)。70点以上が打診買いの候補(#9)。", DISCLAIMER]
    return "\n".join(lines)


def _m(m: dict, k: str, fmt: str = "{:+.1f}%") -> str:
    v = m.get(k)
    return "—" if v is None or v != v else fmt.format(v)


def metrics_table(cols: dict[str, dict]) -> str:
    rows = [("期間", lambda m: f"{m.get('start')}〜{m.get('end')}"),
            ("リターン(期間)", lambda m: _m(m, "total_return_pct")),
            ("年率リターン", lambda m: _m(m, "annual_return_pct")),
            ("TOPIX(期間)", lambda m: _m(m, "topix_return_pct")),
            ("TOPIX超過(年率)", lambda m: _m(m, "excess_annual_pct")),
            ("情報比", lambda m: _m(m, "information_ratio", "{:.2f}")),
            ("シャープレシオ", lambda m: _m(m, "sharpe", "{:.2f}")),
            ("最大ドローダウン", lambda m: _m(m, "max_drawdown_pct")),
            ("TOPIX最大下落", lambda m: _m(m, "topix_max_drawdown_pct")),
            ("平均の投資比率", lambda m: _m(m, "exposure_pct", "{:.0f}%")),
            ("銘柄数(うち期末保有)", lambda m: f"{m.get('positions', 0)}({m.get('positions', 0) - m.get('closed', 0)})"),
            ("勝率", lambda m: _m(m, "win_rate_pct", "{:.0f}%")),
            ("損益比", lambda m: _m(m, "payoff", "{:.2f}")),
            ("点数とリターンの順位相関", lambda m: _m(m, "score_return_spearman", "{:+.2f}")),
            ("単元不足で見送り", lambda m: str(m.get("skipped_lot", 0)))]
    names = list(cols)
    out = ["| 指標 | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for label, f in rows:
        out.append(f"| {label} | " + " | ".join(f(cols[n]) for n in names) + " |")
    return "\n".join(out)


def write_backtest(rep: Report, out_dir: str) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    best = rep.best
    md = [
        "# 上岡ルール バックテスト結果", "",
        f"調整期間 {rep.train[0]}〜{rep.train[1]} / 検証期間 {rep.test[0]}〜{rep.test[1]}", "",
        "## 検証期間(out-of-sample)の成績", "",
        "閾値を決めるのに使っていない期間です。判断にはこちらを使います。", "",
        metrics_table({"本人比重(既定値)": rep.test_default, "調整後": rep.test_tuned}), "",
        "## 調整期間(in-sample)との比較", "",
        "調整期間だけ良く、検証期間で大きく落ちる場合は、閾値がその期間に合わせすぎ(過学習)の疑いがあります。", "",
        metrics_table({"調整期間・本人比重": rep.train_default or {}, "調整期間・調整後": rep.train_tuned or {},
                       "検証期間・本人比重": rep.test_default, "検証期間・調整後": rep.test_tuned}), "",
        f"調整後の閾値: {'毎日の上位 %d 銘柄' % best.top_n_daily if best.top_n_daily else '候補の点数 %g 点以上' % best.min_score}、"
        f"2回目 {best.add2:+.0%}・3回目 {best.add3:+.0%}・損切り 3回目から{best.stop_from_add3:+.0%}・"
        f"リスクリワード {best.min_rr:g}以上・同時保有 最大{best.max_positions}銘柄", "",
        "## 1年ごとの成績(既定値で全期間を通して運用)", "",
        "調整期間の年は、閾値を選ぶのに使った期間なので参考値です。", "",
        (rep.yearly.to_markdown(index=False) if _has_tabulate() else rep.yearly.to_string(index=False))
        if rep.yearly is not None and len(rep.yearly) else "—", "",
        "## 地合い判定の効果(検証期間・既定値)", "",
        metrics_table({"判定なし": rep.ablation["none"], "指数トレンドのみ": rep.ablation["trend"],
                       "全部入り": rep.ablation["full"]}), "",
        "## 売却理由と買った時の局面(検証期間・既定値)", "",
        f"売却理由: {json.dumps(rep.test_default.get('exit_reasons', {}), ensure_ascii=False)}", "",
        f"買った時の局面: {json.dumps(rep.test_default.get('entry_regimes', {}), ensure_ascii=False)}", "",
        f"局面の日数: {json.dumps(rep.test_default.get('regime_days', {}), ensure_ascii=False)}", "",
        "## 調整期間の総当たり", "", rep.tuning.round(2).to_markdown(index=False) if _has_tabulate() else rep.tuning.round(2).to_string(index=False), "",
        "## ルールの区分", "",
        f"42件のうち {HONIN} {_count(HONIN)}件、{HONIN_KASETSU} {_count(HONIN_KASETSU)}件、{KASETSU} {_count(KASETSU)}件。", "",
        rules_table(), "",
        "## 注意", "",
        *(["- 検証期間が1年未満です。季節性(ハロウィン・夏枯れ)や12か月の時間切れを確かめるには短すぎます。"]
          if rep.test_default.get("days", 0) < 240 else []),
        "- 期末に保有中の銘柄は時価で評価しています(売却したことにはしていません)。",
        "- 信用評価損益率は J-Quants に無いため、戦時は TOPIX の直近高値からの下落率(−15%)で判定しています。",
        "- 手数料・滑りは片道0.1%ずつ。税金は引いていません。",
        "- 検証期間の結果を見て閾値を直すと、その期間はもう検証に使えません。",
        "", DISCLAIMER,
    ]
    path = out / "backtest_report.md"
    path.write_text("\n".join(md), encoding="utf-8")
    (out / "best_params.json").write_text(json.dumps(best.as_dict(), ensure_ascii=False, indent=1, default=list),
                                          encoding="utf-8")
    rep.default_result.trades_frame().to_csv(out / "trades_default.csv", index=False)
    rep.tuned_result.trades_frame().to_csv(out / "trades_tuned.csv", index=False)
    pd.DataFrame({"default": rep.default_result.equity, "tuned": rep.tuned_result.equity}).to_csv(out / "equity.csv")
    if rep.full_result is not None:
        rep.full_result.equity.rename("equity").to_csv(out / "equity_full.csv")
    return path


def _count(kind: str) -> int:
    return sum(r.kind == kind for r in RULES)


def _has_tabulate() -> bool:
    try:
        import tabulate  # noqa: F401
        return True
    except ImportError:
        return False


VERSION_LABEL = {"current": "現行版", "improved": "改善版", "wide": "分散拡大版", "focus": "集中版", "supply": "サプライチェーン版"}


def compare_table(reps: dict) -> str:
    cols = {}
    for name, r in reps.items():
        lab = VERSION_LABEL.get(name, name)
        cols[f"{lab}・調整期間"] = r.train_tuned or {}
        cols[f"{lab}・検証(調整後)"] = r.test_tuned
        cols[f"{lab}・検証(既定値)"] = r.test_default
    return metrics_table(cols)


def write_comparison(reps: dict, out_dir: str) -> Path:
    from .spec import VERSIONS
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    r = next(iter(reps.values()))
    md = ["# 版ごとの比較", "",
          f"調整期間 {r.train[0]}〜{r.train[1]} / 検証期間 {r.test[0]}〜{r.test[1]}", "",
          *[f"- {VERSION_LABEL.get(k, k)}: {VERSIONS.get(k, '')}" for k in reps], "",
          "判断には「検証」の列(調整に使っていない期間)を使います。", "",
          compare_table(reps), "",
          "各版の詳細: " + "、".join(f"{k}/backtest_report.md" for k in reps), "", DISCLAIMER]
    path = out / "comparison.md"
    path.write_text("\n".join(md), encoding="utf-8")
    return path
