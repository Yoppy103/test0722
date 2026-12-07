# 上岡式AI銘柄推奨システム(kamioka)

上岡正明氏の公開YouTube動画から売買ルールを **出典(動画ID・秒)付き** で抽出し、
「本人が語ったルール」と「AIが機械化した仮説」を分けて管理します。承認したルールだけを、
日本株の採点と仮想売買の検証に使います。

> ⚠ 研究・検証用のツールです。投資助言ではなく、利益を保証するものでもありません。

設計書: https://claude.ai/artifact/41sntXXbpBBDbjFJgSRXwW

## 分担

| 作業 | どこで | 方法 |
|---|---|---|
| 動画一覧の取得 | 手元のPC | `fetch-videos`(YouTube Data API) |
| 文字起こしからルール抽出 | Chrome | Claude in Chrome が動画ページの「文字起こし」を読み、JSONにまとめる |
| 取り込み・承認 | 手元のPC | `import` → `rules` / `show` → `approve` / `reject` |
| 株価取得・採点・仮想売買 | 手元のPC | J-Quants API V2(`stock_predictor` の指標・売却戦略を流用) |

字幕の全文は保存しません。保存するのは要約・80文字以内の引用・時刻だけです。

## セットアップ

```bash
pip install -r stock_predictor/requirements.txt
python -m kamioka setup        # APIキーを聞いて .env に保存(以後は自動で読む)
```

キーは画面に表示されず、リポジトリ直下の `.env`(Git には登録されない)に保存されます。
環境変数 `JQUANTS_API_KEY` / `YOUTUBE_API_KEY` を設定していればそちらが優先されます。

## 使い方

```bash
# 試験抽出(重要動画3本・16ルール)を取り込む
python -m kamioka import kamioka/data/trial_extraction_2026-11-16.json
python -m kamioka rules --status pending
python -m kamioka show R1234abcd        # 出典の動画リンク(時刻付き)と仮説を確認
python -m kamioka approve R1234abcd H5678efgh

# 動画一覧を取得し、未処理の投資動画を Chrome 拡張に渡す
python -m kamioka fetch-videos --max 300
python -m kamioka queue --limit 30

# J-Quants の接続確認
python -m kamioka prices 7203
```

## ルールの有効開始日

ルールの有効開始日は根拠動画の **公開日** です(撮影日ではない)。バックテストでは既定でこの日より
前の判断にルールを使いません(`KnowledgeStore.active_hypotheses`)。比較用に全期間へ適用する版も選べます。

## 抽出JSONの形式

`kamioka/extraction.py` の docstring と `kamioka/data/trial_extraction_2026-11-16.json` を参照。
出典のないルール、80文字を超える引用、存在しない出典キーは取り込み時に拒否されます。

## 採点とバックテスト(第2・3段階)

ルール化仕様: https://claude.ai/artifact/2TgUPN31ZBQK68zj48Gk9W の「売買ルール一覧」42件をコード化しています。
`python -m kamioka spec` で、各ルールの区分([本人] / [本人+仮説] / [仮説])と実装箇所を表示します。
閾値はすべて `kamioka/spec.py` の `Params` にあり、多くは AI の仮説です。

### 採点(100点)

| 区分 | 項目 | 配点 |
|---|---|---|
| タイミング 50 | 52週レンジの底値圏(3増が2個以上の銘柄だけ) 20 / 相場の局面 15 / 反転の兆し 10 / 季節性 5 | 50 |
| テクニカル 30 | 25日線乖離 10 / ボリンジャー−2σ 5 / 200日線の向き 10 / 信用倍率 5 | 30 |
| 銘柄 20 | 3増 10 / 割安(業種中央値以下のPER、PBR1.5倍以下) 5 / 業種の6か月の強さ 5 | 20 |

除外: 25日平均売買代金1億円未満、上場250営業日未満、25日線乖離+5%超、200日線が60営業日前比−5%未満、
3増が0個、決算後の窓開け下落(10営業日)・三空(20営業日)。70点以上が翌営業日の打診買いの候補です。

相場の局面は TOPIX から「過熱 / 平時 / 調整(2段下げ) / 戦時 / 崩壊(3段下げ)」に分け、売買の動き方を切り替えます。
信用評価損益率は J-Quants に無いため、戦時は TOPIX の直近高値からの下落率(−15%)で代用しています。

### 仮想売買(日次・中長期)

- 1銘柄の予算を3等分。1回目は翌日寄付き、2回目は1回目から−8%、3回目は−15%
- 利確も3分割: 平時 +25/+50/+75%(平均取得単価比)、戦時に買った株は +50/+100/+150%。1〜2月と過熱時は1段目を+20%に前倒し
- 最終分は25日線を終値で割ったら翌日売る。損切りは3回目から−10%(戦時は発動しない)。12か月で+10%未満なら入れ替え
- 1銘柄は資金の5%以内・最大20銘柄・1業種25%以内、現金は常に20%(過熱時30%)以上残す。戦時は現金で買う
- 既存 stock_predictor の「金曜に全決済」は使いません

### 使い方

```bash
# 擬似データで動作確認(ネット接続・APIキー不要)
python -m kamioka score --synthetic
python -m kamioka backtest --synthetic

# J-Quants(Standard)で全銘柄を取得。日別にキャッシュするので2回目以降は速い
python -m kamioka setup        # 初回だけ
python -m kamioka fetch-data --start 2023-05-01          # 1年のバックテストに要る約2年半分(約16分)
python -m kamioka score --date 2026-11-27 --csv ranking.csv
python -m kamioka score --show-excluded --limit 100      # 除外された銘柄も理由付きで
python -m kamioka backtest --lot 1                       # 直近3年: 前半2年で調整、後半1年で検証。現行版と改善版を比べる
python -m kamioka analyze                                # ルールごとの効き目(採点項目・除外条件・売買ルール)
python -m kamioka backtest --years 8 --lot 1             # 約8年(取得に約1時間、メモリ数GB)
```

バックテストは期間の前半2/3(既定の3年なら2年)で閾値の候補を総当たりし、後半で「本人の比重どおりの既定値」と
「調整後の値」を新しい資金で一度だけ実行して TOPIX と比べます。地合い判定の有無(なし / 指数トレンドのみ /
全部入り)の比較、調整期間と検証期間の成績の比較(過学習の確認)、売却理由、点数とリターンの順位相関も `data/backtest/backtest_report.md` に出ます。

任意の入力: `--macro`(date,usdjpy,us10y,vix の CSV。#42 の為替・金利補正とVIX)、`--events`(FOMC・日銀・
雇用統計・CPI の日付。#21)。無い場合はその補正をかけません。

### 現行版と改善版

`backtest` は既定で3つの設定(現行版・改善版・分散拡大版)を同じ期間で比べます(`--version current` / `improved` / `wide` で1つだけ)。
分散拡大版は改善版の同時保有を20→60銘柄に増やし、業種の上限を保有の時価で数えます。調整期間では「毎日の上位N(5/10/20)」と「同時保有の上限(40/60/80)」を総当たりします。

- 現行版: 仕様書どおり(本人の比重5:3:2、70点以上を候補)
- 改善版: 2026-11-30 のルール分析(3年分の実データ)を受けた変更 [仮説]。毎日の点数上位10銘柄を候補、監視リスト300、
  割安 5→15点・業種の強さ 5→10点、底値圏 20→5点、3増は点数から外して除外条件だけに、時間切れ(#32)なし、リスクリワード 2→1。
  配点を変えても満点は100点にそろえます。

## 毎日の仮想売買(paper)

```
python3 -m kamioka paper
```

- 初めて実行した日が開始日になり、設定(既定は分散拡大版・元手1000万円・1株単位)を `data/paper/config.json` に固定します。
- 毎日実行すると、開始日から最新の営業日までを同じ売買ルールでたどり、次を出します。
  成績(開始からのリターンと TOPIX の比較)、明日の注文、保有銘柄(買い増し・損切り・利確の値段つき)、今日の約定、点数上位10銘柄。
- 保存先: `data/paper/report.md`(最新)、`data/paper/history/日付.md`(その日の控え。書き換えません)、
  `fills.csv`(約定)、`trades.csv`(銘柄ごとの損益)、`equity.csv`(資産と TOPIX の推移)。
- J-Quants の当日分は夕方に出るので、平日の夜に実行してください。
- 始め直すときは `python3 -m kamioka paper --reset`。

### GitHub Actions で毎日自動実行する

`.github/workflows/kamioka-paper.yml` が平日 19:23(予備 22:47、日本時間)に `paper` を実行します(main に入っている必要があります)。

1. リポジトリの Settings → Secrets and variables → Actions → New repository secret で、名前 `JQUANTS_API_KEY`、値に J-Quants の APIキーを登録
2. Actions → 「上岡ルール 仮想売買(毎日)」→ Run workflow で一度手動実行(初回はデータ取得に時間がかかります)
3. 結果は実行画面の Summary と、`paper-results` ブランチの `report.md` / `history/` で見られます

記録は `paper-results` ブランチに積み上がり、次回はそこから続きます。Mac で `paper` を実行した記録とは別物です。

## サプライチェーン連動(supply) [仮説]

大口顧客(トヨタ・ホンダ・任天堂・NTT・TSMC・エヌビディア・アップルなど)に良い知らせが出たら、その仕入先の日本株に加点します。

- 取引先の表: `kamioka/data/supply_chain.csv`(仕入先コード、顧客、依存度 weight 1.0/0.5)。試作は AI が公開情報の知識から作ったもので、有価証券報告書での裏取りはまだです。行を足せばそのまま使えます。
- きっかけ: 国内の顧客は「営業利益予想の上方修正 +5%以上」と「決算翌日に株価が TOPIX より +3%以上強い」。海外の顧客は「1日で指数より +5%以上強い」(yfinance、取れなければ stooq)。
- 加点: きっかけから20営業日、仕入先に 10点 × weight(`Params.w_supply`, `supply_days`)。売買ルールは分散拡大版のまま。

```bash
python -m kamioka supply                         # イベント・スタディ(きっかけの後、仕入先が TOPIX に勝ったか)
python -m kamioka backtest --version supply --lot 1   # 分散拡大版(加点なし)とサプライチェーン版(加点あり)を比較
```

GitHub Actions の「上岡ルール バックテスト」で version に `supply` を入れても実行できます。
