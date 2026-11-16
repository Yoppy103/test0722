# 上岡式AI銘柄推奨システム(kamioka)

上岡正明氏の公開YouTube動画から売買ルールを **出典(動画ID・秒)付き** で抽出し、
「本人が語ったルール」と「AIが機械化した仮説」を分けて管理します。承認したルールだけを、
日本株の採点と仮想売買の検証(第2・3段階で実装予定)に使います。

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
export YOUTUBE_API_KEY=...     # Google Cloud で発行(動画一覧の取得用)
export JQUANTS_API_KEY=...     # J-Quants のダッシュボードで発行(株価用)
```

キーはチャットやリポジトリに書かず、環境変数で渡してください。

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
