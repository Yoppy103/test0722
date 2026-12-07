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
    sub.add_parser("check", help="保存したキーで J-Quants に接続できるか確かめる(原因と直し方を表示)")
    args = ap.parse_args(argv)
    from .envfile import load_env
    load_env()
    if args.cmd == "setup":
        return _setup()
    if args.cmd == "check":
        ok, msg = check_jquants()
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1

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
TRADING_COMMANDS = ("spec", "fetch-data", "score", "backtest", "analyze", "paper", "mentions", "supply")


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
    b.add_argument("--start", help="バックテスト開始日(既定: 終了日の --years 年前)")
    b.add_argument("--years", type=float, default=3, help="期間の長さ(年)。既定3年 = 前半2年で調整・後半1年で検証")
    b.add_argument("--end", help="終了日(既定: データの最終日)")
    b.add_argument("--train-frac", type=float, default=2 / 3, help="調整期間の割合(既定 2/3 = 3年なら前半2年)")
    b.add_argument("--capital", type=float, default=10_000_000)
    b.add_argument("--lot", type=int, default=100, help="売買単位(単元未満株で試すなら 1)")
    b.add_argument("--out", default="data/backtest")
    b.add_argument("--version", choices=["all", "both", "current", "improved", "wide", "focus", "supply"], default="all",
                   help="all = 現行版・改善版・分散拡大版を同じ期間で比べる(既定)。both = 現行版と改善版。"
                        "supply = 分散拡大版とサプライチェーン版(取引先の加点あり)を比べ、イベント・スタディも出す")
    b.add_argument("--grid", choices=["none", "default", "topn", "wide", "retune", "focus", "supply"],
                   help="調整期間で総当たりする閾値の組(既定: 版ごと)。retune = 仮説の閾値を広く再調整(48通り)")
    _add_data_args(b)
    a = sub.add_parser("analyze", help="ルールごとの効き目(採点項目・除外条件・売買ルール)を分析")
    a.add_argument("--years", type=float, default=3)
    a.add_argument("--end")
    a.add_argument("--capital", type=float, default=10_000_000)
    a.add_argument("--lot", type=int, default=1)
    a.add_argument("--out", default="data/analysis/rule_analysis.md")
    _add_data_args(a)
    sp = sub.add_parser("supply", help="サプライチェーン連動の検証: 大口顧客の良い知らせのあと、仕入先が TOPIX に勝ったか")
    sp.add_argument("--years", type=float, default=3)
    sp.add_argument("--end")
    sp.add_argument("--train-frac", type=float, default=2 / 3)
    sp.add_argument("--out", default="data/backtest/supply_study")
    _add_data_args(sp)
    pp = sub.add_parser("paper", help="毎日の仮想売買: 最新データで推奨・明日の注文・保有・損益・TOPIX比較を出す")
    pp.add_argument("--version", choices=["wide", "focus", "improved", "current"], default="wide",
                    help="初回だけ有効。どの版で仮想売買するか(既定: 分散拡大版)")
    pp.add_argument("--capital", type=float, default=10_000_000, help="初回だけ有効。仮想の元手")
    pp.add_argument("--lot", type=int, default=1, help="初回だけ有効。売買単位(既定1株=単元未満株)")
    pp.add_argument("--start", help="初回だけ有効。開始日(既定: データの最終日)")
    pp.add_argument("--params", help="初回だけ有効。backtest が出した best_params.json の閾値で始める")
    pp.add_argument("--reset", action="store_true", help="記録を消して、今日から始め直す")
    pp.add_argument("--out", default="data/paper")
    _add_data_args(pp)
    mn = sub.add_parser("mentions", help="動画で挙げた銘柄を翌営業日に買って持った場合の成績(TOPIX・オルカン比較)")
    mn.add_argument("--input", default="kamioka/data/mentions.csv", help="date,code,name,video_id の CSV")
    mn.add_argument("--out", default="data/mentions")
    mn.add_argument("--cache", default="data/jquants_cache")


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
    if getattr(args, "cmd", "") == "supply" or getattr(args, "version", "") == "supply":
        _attach_supply(ds)
    return ds


def _attach_supply(ds) -> None:
    """取引先の表と、海外の顧客の株価(yfinance)を Dataset に付ける。"""
    from . import supply
    ds.supply_rel = supply.load_relations()
    tick = supply.foreign_tickers(ds.supply_rel)
    if tick and ds.dates:
        ds.foreign_close = supply.fetch_foreign(tick, ds.dates[0], ds.dates[-1],
                                                log=lambda m: print(m, file=sys.stderr))


def _progress(r: dict) -> None:
    ex = r.get("excess_annual_pct")
    ex = "—" if ex is None or ex != ex else f"{float(ex):+.1f}%"
    cand = f"毎日上位{r['top_n_daily']}銘柄" if r.get("top_n_daily") else f"候補{r['min_score']}点以上"
    print(f"  調整: {cand}・保有上限{r.get('max_positions')} / 2回目{r['add2']:+.0%}・3回目{r['add3']:+.0%}"
          f"・損切り{r.get('stop_from_add3', 0):+.0%}・RR{r.get('min_rr')} → TOPIX超過(年率){ex}・銘柄数{r['positions']}",
          file=sys.stderr)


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
    if args.cmd == "mentions":
        from pathlib import Path
        from . import mentions
        from .jquants_data import JQuantsLoader
        loader = JQuantsLoader(cache_dir=args.cache, log=lambda m: print(m, file=sys.stderr))
        print(mentions.run(Path(args.input), Path(args.out), loader, log=lambda m: print(m, file=sys.stderr)))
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
        if start is None and not args.synthetic:
            start = (end or date.today()) - timedelta(days=int(365 * args.years))
        ds = _dataset(args, start, end)
        end = end or ds.dates[-1]
        start = start or end - timedelta(days=int(365 * args.years))
        start = max(start, ds.dates[0])
        from .spec import VERSIONS, preset
        names = {"all": ["current", "improved", "wide"], "both": ["current", "improved"],
                 "supply": ["wide", "supply"]}.get(args.version, [args.version])
        reps = {}
        for name in names:
            print(f"--- {VERSIONS[name]}", file=sys.stderr)
            base = preset(name).with_(grid_name=args.grid) if args.grid and args.version != "supply" else preset(name)
            reps[name] = bt.walk_forward(ds, start, end, base, args.train_frac, args.capital, args.lot,
                                         progress=_progress)
            report.write_backtest(reps[name], f"{args.out}/{name}")
        rep = next(iter(reps.values()))
        print(f"調整期間(in-sample) {rep.train[0]}〜{rep.train[1]} / 検証期間(out-of-sample) {rep.test[0]}〜{rep.test[1]}")
        table = report.compare_table(reps)
        print(table)
        path = report.write_comparison(reps, args.out)
        print(f"\n詳細: {path}")
        if "supply" in reps:
            print(_supply_study(ds, rep.train, rep.test, f"{args.out}/supply_study"))
        print(report.DISCLAIMER)
        return 0
    if args.cmd == "paper":
        return _paper(args)
    if args.cmd == "supply":
        from . import backtest as bt
        end = date.fromisoformat(args.end) if args.end else None
        start = None if args.synthetic else (end or date.today()) - timedelta(days=int(365 * args.years))
        ds = _dataset(args, start, end)
        end = end or ds.dates[-1]
        start = max(start or end - timedelta(days=int(365 * args.years)), ds.dates[0])
        train, test = bt.split_dates(ds, start, end, args.train_frac)
        print(_supply_study(ds, train, test, args.out))
        return 0
    if args.cmd == "analyze":
        from pathlib import Path
        from .analysis import format_analysis, run_analysis
        end = date.fromisoformat(args.end) if args.end else None
        start = None if args.synthetic else (end or date.today()) - timedelta(days=int(365 * args.years))
        ds = _dataset(args, start, end)
        end = end or ds.dates[-1]
        start = max(start or end - timedelta(days=int(365 * args.years)), ds.dates[0])
        print("分析中です(数分〜十数分かかります)…", file=sys.stderr)
        res = run_analysis(ds, start, end, args.capital, args.lot,
                           progress=lambda r: print(f"  {r['変更']}: TOPIX超過 {r['TOPIX超過(年率)%']:+.1f}%", file=sys.stderr))
        text = format_analysis(res)
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(text)
        print(f"保存しました: {out}")
        return 0
    return 1


def _supply_study(ds, train, test, out) -> str:
    from . import supply
    from .scoring import compute
    from .spec import preset
    p = preset("supply")
    tradable = compute(ds, p).total.notna()   # 除外条件に当たっていない(ルール上買えた)日
    path = supply.write_study(ds, p, out, train, test, tradable=tradable)
    return path.read_text(encoding="utf-8")


def _paper(args) -> int:
    import shutil
    from pathlib import Path
    from .paper import PaperConfig, init_config, run_paper
    out = Path(args.out)
    if args.reset and out.exists():
        shutil.rmtree(out)
        print("これまでの仮想売買の記録を消しました。", file=sys.stderr)
    cfg_path = out / "config.json"
    cfg = PaperConfig.load(cfg_path) if cfg_path.exists() else None
    start = cfg.start if cfg else (date.fromisoformat(args.start) if args.start else None)
    ds = _dataset(args, start or date.today() - timedelta(days=7), None)
    if cfg is None:
        start = start or ds.dates[-1]
        start = min(d for d in ds.dates if d >= start) if any(d >= start for d in ds.dates) else ds.dates[-1]
        extra = json.loads(Path(args.params).read_text(encoding="utf-8")) if args.params else None
        cfg = init_config(out, start, args.version, args.capital, args.lot, extra)
        print(f"仮想売買を {start} から始めます(設定を {cfg_path} に保存。以後は毎日同じ設定で続きます)。", file=sys.stderr)
    text, _ = run_paper(ds, cfg, out)
    print(text)
    print(f"\n保存しました: {out / 'report.md'}(日付ごとの控えは {out / 'history'}/)")
    return 0


def _setup() -> int:
    """キーを画面に表示せずに聞き、.env(.gitignore 済み)に保存して接続を確かめる。"""
    import getpass
    from .envfile import ENV_FILE, save_key
    key = clean_key(getpass.getpass("J-Quants の APIキーを貼り付けて Enter(画面には表示されません): "))
    if not key:
        print("キーが空なので保存しませんでした", file=sys.stderr)
        return 1
    print(f"受け取ったキー: {len(key)} 文字(先頭 {key[:3]}…)")
    warn = key_warning(key)
    if warn:
        print("注意: " + warn, file=sys.stderr)
    save_key("JQUANTS_API_KEY", key)
    yt = clean_key(getpass.getpass("YouTube の APIキー(無ければそのまま Enter): "))
    if yt:
        save_key("YOUTUBE_API_KEY", yt)
    print(f"保存しました: {ENV_FILE.resolve()}(Git には登録されません)")
    ok, msg = check_jquants()
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def clean_key(raw: str) -> str:
    """貼り付けで混ざりやすい空白・改行・引用符・「x-api-key:」などの前置きを取り除く。"""
    k = "".join(raw.split()).strip("\"'")
    for prefix in ("x-api-key:", "JQUANTS_API_KEY=", "APIキー:", "APIキー："):
        if k.lower().startswith(prefix.lower()):
            k = k[len(prefix):]
    return k


def key_warning(key: str) -> str | None:
    if key.count(".") >= 2 and len(key) > 200:
        return ("リフレッシュトークン/IDトークン(旧方式 V1)のようです。今のJ-Quantsでは使えません。"
                "ダッシュボードの「APIキー」を発行してコピーしてください。")
    if "@" in key:
        return "メールアドレスのようです。必要なのはダッシュボードで発行する「APIキー」です。"
    if len(key) < 16:
        return "キーが短すぎます。途中までしかコピーできていないかもしれません。"
    return None


def check_jquants() -> tuple[bool, str]:
    """J-Quants に接続し、失敗したら原因と直し方を返す。キーそのものは表示しない。"""
    try:
        import requests  # noqa: F401
        from .jquants import JQuantsClient
    except ImportError as e:
        return False, (f"必要なパッケージが入っていません({e.name})。\n"
                       "直し方: 次を実行してから、もう一度 setup してください。\n"
                       "  python3 -m pip install -r stock_predictor/requirements.txt")
    import requests
    try:
        n = len(JQuantsClient().get_all("/equities/master"))
        return True, f"J-Quants に接続できました(銘柄一覧 {n} 件)。設定は完了です。"
    except requests.exceptions.SSLError:
        return False, ("通信の証明書を確認できませんでした(Mac の Python でよく起きます)。\n"
                       "直し方: Finder で「アプリケーション」→「Python 3.x」フォルダを開き、"
                       "「Install Certificates.command」をダブルクリック。終わったらもう一度 setup してください。")
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
        return False, "J-Quants のサーバーにつながりませんでした。ネット接続を確認して、もう一度 setup してください。"
    except requests.exceptions.HTTPError as e:
        code = e.response.status_code if e.response is not None else None
        detail = _api_message(e.response)
        if code in (401, 403):
            return False, (f"キーが受け付けられませんでした(HTTP {code}{': ' + detail if detail else ''})。\n"
                           "直し方: J-Quants のサイトにログインし、ダッシュボードの「APIキー」をコピーし直して、"
                           "もう一度 setup してください。メールアドレス・パスワード・リフレッシュトークンでは接続できません。")
        if code == 429:
            return False, "アクセスが多すぎると言われました。1分ほど待ってから、もう一度 setup してください。"
        return False, f"J-Quants がエラーを返しました(HTTP {code}{': ' + detail if detail else ''})。"
    except RuntimeError as e:   # キー未設定
        return False, str(e)
    except Exception as e:  # noqa: BLE001
        return False, f"予期しないエラーです: {type(e).__name__}: {e}"


def _api_message(resp) -> str:
    try:
        body = resp.json()
        return str(body.get("message") or body.get("error") or "")[:200]
    except Exception:  # noqa: BLE001
        return ""
