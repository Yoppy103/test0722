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
    ap = argparse.ArgumentParser(prog="kamioka", description="上岡式AI銘柄推奨システム(第1段階: 知識づくり)")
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
    args = ap.parse_args(argv)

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
