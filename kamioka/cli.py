"""コマンドライン。例: python -m kamioka --db data/kamioka.db status"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta

from .knowledge import KnowledgeStore, fmt_sec, video_url

DISCLAIMER = "※ 研究・検証用です。投資助言ではありません。"
DEFAULT_DB = "data/kamioka.db"
CHANNEL = "@kamioka01"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="kamioka", description="上岡式AI銘柄推奨システム(知識づくり・採点・バックテスト)")
    ap.add_argument("--db", default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch-videos", help="YouTube Data API で動画一覧を取得(YOUTUBE_API_KEY が必要)")
    f.add_argument("--channel", default=CHANNEL)
    f.add_argument("--max", type=int, help="取得する最大本数(新しい順)")
    f.add_argument("--since", help="この日付(YYYY-MM-DD)以降の動画だけ取得")
    q = sub.add_parser("queue", help="Chrome拡張で処理する投資動画の一覧(未処理・新しい順)")
    q.add_argument("--limit", type=int, default=30)
    q.add_argument("--json", action="store_true")
    i = sub.add_parser("import", help="抽出結果のJSONを取り込む")
    i.add_argument("file")
    r = sub.add_parser("rules", help="ルール一覧")
    r.add_argument("--status", choices=["pending", "approved", "rejected"])
    s = sub.add_parser("show", help="ルールの出典と仮説を表示")
    s.add_argument("rule_id")
    for name, st in (("approve", "approved"), ("reject", "rejected")):
        p = sub.add_parser(name, help=f"ルール(R...)または仮説(H...)を{st}にする")
        p.add_argument("ids", nargs="+")
        p.set_defaults(status=st)
    sub.add_parser("status", help="件数の確認")
    pr = sub.add_parser("prices", help="J-Quants から日足を取得して表示(JQUANTS_API_KEY が必要)")
    pr.add_argument("code")
    pr.add_argument("--days", type=int, default=30)
    _add_trading_commands(sub)
    sub.add_parser("setup", help="APIキー(J-Quants・YouTube)を入力して .env に保存。以後は自動で読む")
    args = ap.parse_args(argv)
    from .envfile import load_env
    load_env()
    if args.cmd == "setup":
        return _setup()

    if args.cmd in TRADING_COMMANDS:
        return _trading(args)
    store = KnowledgeStore(args.db)
    if args.cmd == "fetch-videos":
        from .youtube import YouTubeClient
        videos = YouTubeClient().list_videos(args.channel, args.max, args.since)
        store.upsert_videos(videos)
        inv = sum(v.category == "investment" for v in videos)
        print(f"{len(videos)} 本を保存しました(うち投資動画と判定 {inv} 本)")
    elif args.cmd == "queue":
        rows = store.queue(args.limit)
        if args.json:
            print(json.dumps([{"video_id": v["video_id"], "title": v["title"], "published_at": v["published_at"],
                               "url": video_url(v["video_id"])} for v in rows], ensure_ascii=False, indent=1))
        else:
            for v in rows:
                print(f"{(v['published_at'] or '')[:10]}  {video_url(v['video_id'])}  {v['title']}")
            print(f"\n{len(rows)} 本。Chrome拡張で文字起こしを読み、抽出結果を import してください。")
    elif args.cmd == "import":
        from .extraction import ExtractionError, import_file
        try:
            n = import_file(store, args.file)
        except ExtractionError as e:
            print("取り込めませんでした:\n" + str(e), file=sys.stderr)
            return 1
        print(f"取り込み: 発言 {n['evidence']} / ルール {n['rules']} / 仮説 {n['hypotheses']} / 銘柄言及 {n['mentions']}")
    elif args.cmd == "rules":
        for row in store.rules(args.status):
            flag = " ⚠矛盾あり" if row["conflict"] else ""
            n_ev = len(store.rule_evidence(row["rule_id"]))
            print(f"{row['rule_id']}  [{row['status']}] {row['category']}  {row['statement']}"
                  f"  (出典{n_ev}件, {row['effective_from']}〜){flag}")
    elif args.cmd == "show":
        rows = [x for x in store.rules() if x["rule_id"] == args.rule_id]
        if not rows:
            print("見つかりません", file=sys.stderr)
            return 1
        row = rows[0]
        print(f"{row['rule_id']} [{row['status']}] {row['category']}\n  {row['statement']}")
        if row["note"]:
            print(f"  注: {row['note']}")
        print("出典:")
        for e in store.rule_evidence(args.rule_id):
            print(f"  - {(e['published_at'] or '')[:10]} {e['title']} {fmt_sec(e['start_sec'])} "
                  f"{video_url(e['video_id'], e['start_sec'])}\n    {e['summary']}"
                  + (f"\n    「{e['quote']}」" if e["quote"] else ""))
        print("AI仮説:")
        for h in store.hypotheses(args.rule_id):
            print(f"  - {h['hyp_id']} [{h['status']}] {h['description']}  params={h['params_json']}")
    elif args.cmd in ("approve", "reject"):
        for item in args.ids:
            table = "rules" if item.startswith("R") else "hypotheses" if item.startswith("H") else None
            ok = table is not None and store.set_status(table, item, args.status)
            print(f"{item}: {'更新しました' if ok else '見つかりません'}")
    elif args.cmd == "status":
        c = store.counts()
        print(f"動画 {c['videos']} / 発言 {c['evidence']} / ルール {c['rules']}(承認 {c['rules_approved']}) / "
              f"仮説 {c['hypotheses']} / 銘柄言及 {c['mentions']}")
    elif args.cmd == "prices":
        from .jquants import JQuantsProvider
        end = date.today()
        df = JQuantsProvider().daily(args.code, end - timedelta(days=args.days), end)
        print(df.tail(10).to_string())
        print(DISCLAIMER)
    return 0


# ---------------------------------------------------------------- 採点・バックテスト(第2・3段階)
TRADING_COMMANDS = ("spec", "fetch-data", "score", "backtest")


def _add_data_args(p):
    p.add_argument("--synthetic", action="store_true", help="J-Quants を使わず擬似データで動かす(動作確認用)")
    p.add_argument("--cache", default="data/jquants_cache", help="J-Quants の取得結果を保存するフォルダ")
    p.add_argument("--codes", help="対象をカンマ区切りの銘柄コードに絞る(試し用。既定は全銘柄)")
    p.add_argument("--macro", help="任意: date,usdjpy,us10y,vix の CSV(#42 の為替・金利補正と VIX)")
    p.add_argument("--events", help="任意: date 列の CSV(FOMC・日銀・雇用統計・CPI。#21)")


def _add_trading_commands(sub):
    sub.add_parser("spec", help="42ルールと区分([本人]/[仮説])・実装箇所を表示")
    f = sub.add_parser("fetch-data", help="J-Quants から全銘柄の日足・決算・信用残を取得してキャッシュ(JQUANTS_API_KEY)")
    f.add_argument("--start", required=True)
    f.add_argument("--end", default=date.today().isoformat())
    _add_data_args(f)
    s = sub.add_parser("score", help="指定日の引けで全銘柄を採点し、推奨銘柄のランキングを出す")
    s.add_argument("--date", help="採点日(既定: データの最終日)")
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--csv", help="ランキングを CSV に保存")
    s.add_argument("--show-excluded", action="store_true", help="除外条件で落ちた銘柄も理由付きで表示")
    _add_data_args(s)
    b = sub.add_parser("backtest", help="前半で閾値を調整し、後半で検証するバックテスト")
    b.add_argument("--start", help="バックテスト開始日(既定: 終了日の1年前)")
    b.add_argument("--end", help="終了日(既定: データの最終日)")
    b.add_argument("--train-frac", type=float, default=2 / 3, help="調整期間の割合(既定 2/3 = 1年なら前半8か月)")
    b.add_argument("--capital", type=float, default=10_000_000)
    b.add_argument("--lot", type=int, default=100, help="売買単位(単元未満株で試すなら 1)")
    b.add_argument("--out", default="data/backtest")
    _add_data_args(b)


def _dataset(args, start=None, end=None):
    from .dataset import synthetic_dataset
    from .jquants_data import JQuantsLoader, load_events, load_macro, lookback_start
    if args.synthetic:
        ds = synthetic_dataset()
    else:
        end = end or date.today()
        start = lookback_start(start or end - timedelta(days=365))
        codes = set(args.codes.split(",")) if args.codes else None
        ds = JQuantsLoader(cache_dir=args.cache, log=lambda m: print(m, file=sys.stderr)).load(start, end, codes)
        from .dataset import prune_illiquid
        from .spec import Params
        ds = prune_illiquid(ds, Params().min_turnover)
    if args.macro:
        ds.macro = load_macro(args.macro)
    if args.events:
        ds.events = load_events(args.events)
    return ds


def _trading(args) -> int:
    from . import report
    from .spec import Params, rules_table
    if args.cmd == "spec":
        print(rules_table())
        return 0
    if args.cmd == "fetch-data":
        ds = _dataset(args, date.fromisoformat(args.start), date.fromisoformat(args.end))
        print(f"{len(ds.codes)} 銘柄 × {len(ds.dates)} 営業日 / 決算 {len(ds.fins)} 件 / 信用残 {len(ds.margin)} 件")
        return 0
    if args.cmd == "score":
        from .scoring import compute
        d = date.fromisoformat(args.date) if args.date else None
        ds = _dataset(args, d - timedelta(days=30) if d else None, d)
        d = d if d in ds.dates else max(x for x in ds.dates if d is None or x <= d)
        sc = compute(ds, Params())
        df = sc.ranking(d, ds, include_excluded=args.show_excluded, limit=args.limit)
        print(f"採点日 {d}(この日の引けまでのデータ。翌営業日の寄付きで打診買いする想定)")
        print(report.format_ranking(df, sc.regime.at[d, "regime"]))
        if args.csv:
            df.to_csv(args.csv, index=False)
            print(f"保存しました: {args.csv}")
        return 0
    if args.cmd == "backtest":
        from . import backtest as bt
        end = date.fromisoformat(args.end) if args.end else None
        start = date.fromisoformat(args.start) if args.start else None
        ds = _dataset(args, start, end)
        end = end or ds.dates[-1]
        start = start or end - timedelta(days=365)
        rep = bt.walk_forward(ds, start, end, Params(), args.train_frac, args.capital, args.lot,
                              progress=lambda r: print(f"  調整: {r}", file=sys.stderr))
        path = report.write_backtest(rep, args.out)
        print(report.metrics_table({"本人比重(既定値)": rep.test_default, "調整後": rep.test_tuned}))
        print(f"\n詳細: {path}")
        print(report.DISCLAIMER)
        return 0
    return 1


def _setup() -> int:
    """キーを画面に表示せずに聞き、.env(.gitignore 済み)に保存する。"""
    import getpass
    from .envfile import ENV_FILE, save_key
    key = getpass.getpass("J-Quants の APIキーを貼り付けて Enter(画面には表示されません): ").strip()
    if not key:
        print("キーが空なので保存しませんでした", file=sys.stderr)
        return 1
    save_key("JQUANTS_API_KEY", key)
    yt = getpass.getpass("YouTube の APIキー(無ければそのまま Enter): ").strip()
    if yt:
        save_key("YOUTUBE_API_KEY", yt)
    print(f"保存しました: {ENV_FILE.resolve()}(Git には登録されません)")
    try:
        from .jquants import JQuantsClient
        n = len(JQuantsClient().get_all("/equities/master"))
        print(f"J-Quants に接続できました(銘柄一覧 {n} 件)")
    except Exception as e:  # noqa: BLE001
        print(f"J-Quants への接続を確認できませんでした: {e}", file=sys.stderr)
        print("キーが正しいか、ネット接続を確認して、もう一度 python -m kamioka setup を実行してください。", file=sys.stderr)
        return 1
    return 0
