"""上岡正明の投資手法 ルール化仕様(42ルール)と、コード化に使う閾値。

仕様書: https://claude.ai/artifact/2TgUPN31ZBQK68zj48Gk9W (2026-11-16〜17 作成)

区分:
  本人        内容も数値も本人の発言どおり
  本人+仮説   考え方は本人、閾値はAIが置いた(バックテストで調整する)
  仮説        本人の言及なし

数値はすべて `Params` に集め、バックテストの調整対象を明示する。ルール番号は仕様書の「売買ルール一覧」と同じ。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace

HONIN = "本人"
HONIN_KASETSU = "本人+仮説"
KASETSU = "仮説"


@dataclass(frozen=True)
class Rule:
    no: int
    stage: str
    text: str
    kind: str
    source: str
    where: str  # 実装箇所(未実装なら理由)


RULES: tuple[Rule, ...] = (
    Rule(1, "銘柄選定", "3増(売上・営業利益・配当が前年同期比で増加)を優先。0個なら除外", HONIN_KASETSU, "マネーポスト 2026-10-27", "scoring.K3 / 除外"),
    Rule(2, "銘柄選定", "割安: 予想PER ≤ 業種中央値、PBR ≤ 1.5倍", HONIN_KASETSU, "マネーポスト 2025-07-16", "scoring.V"),
    Rule(3, "銘柄選定", "会社予想が増収・営業増益", HONIN_KASETSU, "マネーポスト 2026-11-03", "scoring(参考表示。点数には入れない)"),
    Rule(4, "銘柄選定", "上位100銘柄を監視リストにし四半期ごとに入替", HONIN_KASETSU, "書籍(ロックオン銘柄、最大100)", "backtest.watchlist"),
    Rule(5, "銘柄選定", "33業種の6か月リターン上位3分の1に加点", HONIN_KASETSU, "動画A(旬の業種)", "scoring.Isector"),
    Rule(6, "銘柄選定", "25日平均売買代金 < 1億円は除外", KASETSU, "—", "除外"),
    Rule(7, "銘柄選定", "上場250営業日未満は除外", KASETSU, "—", "除外"),
    Rule(8, "銘柄選定", "業績好調(3増が2個以上)の銘柄だけ底値圏の点を付ける", HONIN_KASETSU, "動画G(業績と株価を分ける)", "scoring.P52w"),
    Rule(9, "採点", "配分はタイミング50・テクニカル30・銘柄20、70点以上を候補", HONIN_KASETSU, "書籍(5:3:2)", "scoring.total / Params.min_score"),
    Rule(10, "買い", "買い場はテクニカル(移動平均線・RSI・ボリンジャー・信用倍率)で決める", HONIN, "動画C", "scoring(タイミング・テクニカル区分)"),
    Rule(11, "買い", "底値圏: 52週レンジ内の位置 ≤ 0.35", HONIN_KASETSU, "書籍(底値買い)", "scoring.P52w"),
    Rule(12, "買い", "反転: RSI(14)が30未満→30超、または−2σ後に終値 > 5日線", HONIN_KASETSU, "動画A・C", "scoring.R"),
    Rule(13, "買い", "25日線乖離 +5% 超は買わない(飛びつき禁止)", HONIN_KASETSU, "動画C", "scoring.G25 / 除外"),
    Rule(14, "買い", "200日線割れかつ200日線下向き(60日前比 −5% 超)は除外", HONIN_KASETSU, "動画G・J(長期下落波動)", "scoring.T200 / 除外"),
    Rule(15, "買い", "75日線割れは業績好調なら押し目候補", HONIN_KASETSU, "動画G", "scoring(印のみ。除外しない)"),
    Rule(16, "買い", "三空: 決算後の窓開け下落は10営業日、三空なら20営業日買わない", HONIN_KASETSU, "動画G", "除外"),
    Rule(17, "買い", "信用倍率 > 5倍は減点、下落中の信用買い残急増(4週 +30%)も減点", HONIN_KASETSU, "動画C・G", "scoring.Cmargin"),
    Rule(18, "買い", "ハロウィンで買い: 10〜11月は加点、7〜8月(夏枯れ)は減点", HONIN_KASETSU, "動画A・J(勝率7割)", "scoring.Sseason"),
    Rule(19, "買い", "ファンダメンタルズが不変なら1・2日の急落は仕込み場", HONIN, "動画I", "scoring(印のみ)"),
    Rule(20, "買い", "リスクリワード(利確幅÷損切り幅) ≥ 2 のときだけ買う", HONIN_KASETSU, "動画B", "trader.risk_reward"),
    Rule(21, "買い", "FOMC・日銀・米雇用統計・CPIの前営業日は1回目の買いを見送る", KASETSU, "—", "trader(イベント日程CSVがあるとき)"),
    Rule(22, "買い方", "予算を3等分し、打診買い→下落で追加→さらに追加", HONIN, "マネーポスト 2025-07-16", "trader"),
    Rule(23, "買い方", "2回目は1回目から −8%、3回目は −15%", KASETSU, "—", "trader / Params.add2, add3"),
    Rule(24, "買い方", "買う前に利確・損切り・下落時対応を決め、後から動かさない", HONIN, "動画B・C", "trader(約定時に価格を固定)"),
    Rule(25, "売り", "平時に買った株は約1.5倍で売る", HONIN, "マネーポスト 2025-07-16", "trader"),
    Rule(26, "売り", "売りも3分割。平時は +25 / +50 / +75% で1/3ずつ", HONIN_KASETSU, "マネーポスト 2025-07-16", "trader / Params.tp_normal"),
    Rule(27, "売り", "戦時に買った株は +50 / +100 / +150%", HONIN_KASETSU, "マネーポスト 2025-07-16", "trader / Params.tp_war"),
    Rule(28, "売り", "最終分は25日線を終値で割ったら先に売る", KASETSU, "—", "trader"),
    Rule(29, "売り", "1〜2月は利確の1段目を前倒し", HONIN_KASETSU, "動画A・J(2月で売れ)", "trader / Params.tp1_early"),
    Rule(30, "損切り", "3回目の買いから −10% で全量売る(平均取得単価から約 −17%)", KASETSU, "本人は「損失は必要経費」とだけ発言", "trader / Params.stop_from_add3"),
    Rule(31, "損切り", "戦時は損切りを発動しない(暴落で投げ売りしない)", HONIN_KASETSU, "動画C・D・I", "trader"),
    Rule(32, "損切り", "12か月で +10% 未満なら売って入替(時間切れ)", KASETSU, "—", "trader / Params.time_stop_days"),
    Rule(33, "資金管理", "現金を常に2〜3割残す", HONIN, "動画D", "trader / Params.cash_min"),
    Rule(34, "資金管理", "1銘柄は資金の5%以内(最大20銘柄)、1業種25%以内", HONIN_KASETSU, "本人は約120銘柄に分散", "trader"),
    Rule(35, "資金管理", "1取引の最大損失は資金の1%以内", HONIN_KASETSU, "動画B", "trader"),
    Rule(36, "資金管理", "信用取引は使わず現物のみ", HONIN, "動画C・D", "trader(現物のみ)"),
    Rule(37, "地合い", "過熱: 新規は1回目のみ、利確を前倒し、現金を最大30%に", KASETSU, "書籍の天井サインを代用", "regime / trader"),
    Rule(38, "地合い", "平時(TOPIX > 200日線): 通常の3分割買い", HONIN_KASETSU, "マネーポスト(戦時/平時)", "regime"),
    Rule(39, "地合い", "調整(2段下げ = 前回安値割れ): 200日線付近で2・3回目を優先", HONIN, "動画H", "regime / trader"),
    Rule(40, "地合い", "戦時(TOPIXが高値から −15% 以下): 現金で買う", HONIN_KASETSU, "動画E(−15〜−20%)。信用評価損益率はJ-Quantsに無くTOPIXで代用", "regime / trader"),
    Rule(41, "地合い", "崩壊(3段下げ = 52週線も割り安値更新): 新規停止", HONIN_KASETSU, "動画H(シナリオ変更)", "regime / trader"),
    Rule(42, "地合い", "円安/円高で輸出/内需業種に+3点、米金利急上昇で高PER減点、VIX ≥ 30は戦時の補助", HONIN_KASETSU, "動画A・F。VIXは仮説", "scoring / regime(マクロCSVがあるとき)"),
)

RULES_BY_NO = {r.no: r for r in RULES}

# 為替補正で使う業種(33業種名)。[仮説]
EXPORT_SECTORS = ("輸送用機器", "電気機器", "機械", "精密機器")
DOMESTIC_SECTORS = ("小売業", "陸運業", "情報・通信業", "サービス業", "不動産業", "建設業", "食料品", "電気・ガス業")


@dataclass(frozen=True)
class Params:
    """閾値・配点。既定値は仕様書のとおり(本人の比重5:3:2を固定した版)。"""
    # --- 除外条件
    min_turnover: float = 1e8           # #6 25日平均売買代金
    min_listed_days: int = 250          # #7
    max_dev25: float = 0.05             # #13 25日線乖離
    min_slope200: float = -0.05         # #14 200日線の60営業日前比
    strict_200: bool = False            # 格言「MAサポート割れ」: 200日線割れ かつ 下向き(0%未満)も除外する版
    gap_block_days: int = 10            # #16 決算後の窓開け下落
    sanku_block_days: int = 20          # #16 三空
    # --- 配点(タイミング50・テクニカル30・銘柄20)
    w_p52: float = 20
    w_market: float = 15
    w_reversal: float = 10
    w_season: float = 5
    w_dev25: float = 10
    w_boll: float = 5
    w_t200: float = 10
    w_margin: float = 5
    w_k3: float = 10
    w_value: float = 5
    w_sector: float = 5
    w_rev: float = 0                    # [仮説] きっかけ: 会社予想(営業利益)の上方修正から60営業日以内
    w_breakout: float = 0               # [仮説] きっかけ: 底値圏から75日線を上抜け(うねりの転換)
    rev_min: float = 0.05               # 上方修正とみなす幅(+5%以上)
    rev_days: int = 60
    w_supply: float = 0                 # [仮説] サプライチェーン: 大口顧客の良い知らせから supply_days 営業日、仕入先に加点
    supply_days: int = 20
    supply_earn_jump: float = 0.03      # 国内の顧客: 決算翌日に TOPIX より +3% 以上強い = 好決算
    supply_jump: float = 0.05           # 海外の顧客: 1日で指数より +5% 以上強い = 好材料
    breakout_p52: float = 0.35          # 直近60営業日に52週レンジの下から35%以内にいた
    breakout_days: int = 10             # 75日線を上抜けてから10営業日以内
    # --- 採点の閾値
    p52_full: float = 0.20              # #11 p ≤ 0.20 で満点
    p52_zero: float = 0.50              # p = 0.50 で 0
    k3_min_for_p52: int = 2             # #8
    rsi_low: float = 30                 # #12
    rsi_lookback: int = 10
    margin_good: float = 2.0            # #17
    margin_bad: float = 5.0
    margin_surge: float = 0.30          # 4週で +30%
    margin_fall: float = -0.10          # 20営業日で −10%
    pbr_max: float = 1.5                # #2
    fx_move: float = 0.03               # #42 ドル円20日
    fx_bonus: float = 3
    rate_move: float = 0.3              # #42 米金利20日(ポイント)
    rate_penalty: float = 3
    high_per_mult: float = 1.5
    min_score: float = 70               # #9
    top_n_daily: int = 0                # 改善版: 0なら「min_score以上」、1以上なら「その日の点数上位N銘柄」を候補にする
    # --- 売買
    min_rr: float = 2.0                 # #20
    add2: float = -0.08                 # #23
    add3: float = -0.15
    stop_from_add3: float = -0.10       # #30
    use_stop: bool = True               # 分析用: 損切りを使わない版と比べる
    tp_normal: tuple = (0.25, 0.50, 0.75)  # #26
    tp_war: tuple = (0.50, 1.00, 1.50)     # #27
    tp1_early: float = 0.20             # #29, #37 1段目の前倒し
    time_stop_days: int = 250           # #32 約12か月(営業日)
    time_stop_gain: float = 0.10
    cash_min: float = 0.20              # #33
    cash_min_overheat: float = 0.30     # #37
    max_position: float = 0.05          # #34
    max_positions: int = 20
    max_sector: float = 0.25
    sector_by_value: bool = False       # 業種の上限を「保有の時価」で数える(False は1銘柄=5%として数える)
    grid_name: str = ""                 # 調整期間で総当たりする候補の組(backtest.GRIDS)。空なら版に応じて自動
    max_trade_loss: float = 0.01        # #35
    war_budget_mult: float = 1.0        # [仮説] 戦時に買う銘柄の予算を何倍にするか(本人: 暴落時に集中して買う)
    near_ma200: float = 0.03            # #39 200日線付近 = ±3%
    use_watchlist: bool = True          # #4
    watchlist_size: int = 100
    # --- 地合い(regime)
    war_drawdown: float = -0.15         # #40
    overheat_dev200: float = 0.15       # #37
    vix_war: float = 30                 # #42

    def with_(self, **kw) -> "Params":
        return replace(self, **kw)

    def as_dict(self) -> dict:
        return asdict(self)


VERSIONS = {
    "current": "現行版(仕様書どおり。本人の比重5:3:2、70点以上)",
    "improved": "改善版(2026-11-30 分析にもとづく: 上位10銘柄・監視リスト300・割安/業種を重視・仮説ルール緩和)",
    "focus": "集中版(分散拡大版 + きっかけ(上方修正・うねり転換)の点数、20銘柄・1銘柄10%、戦時は予算2倍。1銘柄5%の本人ルールは破る)",
    "supply": "サプライチェーン版(分散拡大版 + 大口顧客の上方修正・好決算・株価急伸から20営業日、仕入先に10点加点)",
    "wide": "分散拡大版(改善版 + 同時保有20→60銘柄・業種上限を時価で計算。現金比率20%と1銘柄5%は本人ルールのまま)",
}


def preset(name: str) -> Params:
    """比較用の設定。improved は 3年分のルール分析(割安#2と業種#5だけに予測力)を受けた変更 [仮説]。"""
    if name == "current":
        return Params()
    if name == "improved":
        return Params(
            top_n_daily=10, min_score=0,          # 案2: 70点以上 → その日の上位10銘柄
            watchlist_size=300,                   # 案2: 監視リスト100 → 300(#4)
            w_value=15, w_sector=10,              # 案3: 割安 5→15、業種の強さ 5→10
            w_p52=5, w_k3=0,                      # 案3: 底値圏 20→5、3増は点数から外し除外条件だけに(#1)
            time_stop_days=10**6,                 # 案4: 時間切れ(#32 仮説)をやめる
            min_rr=1.0,                           # 案4: リスクリワード 2 → 1 に緩める(#20)
        )
    if name == "wide":
        # 改善版は投資比率が平均4割で、残り6割が現金のまま。3分割の1回目(5%の1/3)で止まる銘柄が多く、
        # 20銘柄では最大でも約3割しか投資されない。本人は100銘柄以上に分散しているので、銘柄数を増やして
        # 現金を働かせる [仮説]。1銘柄5%(#34)、現金20%(#33)、1回1%の損失上限(#35)は変えない。
        return preset("improved").with_(max_positions=60, sector_by_value=True, grid_name="wide")
    if name == "focus":
        # 本人の「目利き・タイミング・ここぞの集中」を再現する試み [仮説]。比較用で、#34(1銘柄5%)と#35(1回1%)を緩める
        return preset("wide").with_(w_rev=10, w_breakout=10, top_n_daily=5, max_positions=20, max_position=0.10,
                                    max_trade_loss=0.02, war_budget_mult=2.0, grid_name="focus")
    if name == "supply":
        # 取引先の好材料が仕入先の業績に遅れて効く(先回り)という仮説。売買ルールは分散拡大版のまま、点数だけ足す
        return preset("wide").with_(w_supply=10, supply_days=20, grid_name="supply")
    raise ValueError(f"unknown version: {name}")


def rules_table() -> str:
    lines = ["| # | 段階 | ルール | 区分 | 実装 |", "|---|---|---|---|---|"]
    for r in RULES:
        lines.append(f"| {r.no} | {r.stage} | {r.text} | {r.kind} | {r.where} |")
    return "\n".join(lines)
