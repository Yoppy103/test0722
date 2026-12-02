"""Chrome拡張(Claude in Chrome)などで抽出した結果(JSON)の検証と取り込み。

字幕の全文は保存しない。保存するのは要約と短い引用(QUOTE_MAX文字まで)と時刻だけ。

ファイル形式(例は data/trial_extraction_2026-11-16.json):
{
  "extracted_by": "claude-in-chrome", "extracted_at": "2026-11-16",
  "sources":  [{"video_id": "...", "title": "...", "published_at": "2026-07-08"}],
  "evidence": [{"key": "A-11:44", "video_id": "...", "start_sec": 704, "end_sec": 718,
                "summary": "...", "quote": "..."}],
  "rules":    [{"category": "エントリー", "statement": "...", "evidence": ["A-11:44"],
                "conflict": false, "note": "",
                "hypotheses": [{"description": "...", "params": {"min_win_rate": null}}]}],
  "mentions": [{"code": "7203", "evidence": "A-11:44", "stance": "buy", "horizon": "mid", "reason": "..."}]
}
"""
from __future__ import annotations

import json
from pathlib import Path

from .knowledge import CATEGORIES, KnowledgeStore, Video, stable_id

QUOTE_MAX = 80
STANCES = ("buy", "sell", "neutral")
HORIZONS = ("short", "mid", "long", "unknown")


class ExtractionError(ValueError):
    pass


def validate(doc: dict) -> list[str]:
    """問題点の一覧を返す(空なら取り込み可)。"""
    errs: list[str] = []
    sources = {s.get("video_id"): s for s in doc.get("sources", [])}
    for vid, s in sources.items():
        if not vid or not s.get("published_at"):
            errs.append(f"sources: video_id と published_at は必須 ({s})")
    keys = set()
    for e in doc.get("evidence", []):
        k = e.get("key")
        if not k:
            errs.append(f"evidence: key がない ({e})")
            continue
        if k in keys:
            errs.append(f"evidence {k}: key が重複")
        keys.add(k)
        if e.get("video_id") not in sources:
            errs.append(f"evidence {k}: video_id {e.get('video_id')} が sources にない")
        if not isinstance(e.get("start_sec"), int):
            errs.append(f"evidence {k}: start_sec(整数秒)が必要")
        if not e.get("summary"):
            errs.append(f"evidence {k}: summary が必要")
        if len(e.get("quote") or "") > QUOTE_MAX:
            errs.append(f"evidence {k}: quote は{QUOTE_MAX}文字以内(全文転載を避けるため)")
    for i, r in enumerate(doc.get("rules", [])):
        tag = f"rules[{i}]"
        if r.get("category") not in CATEGORIES:
            errs.append(f"{tag}: category は {CATEGORIES} のいずれか")
        if not r.get("statement"):
            errs.append(f"{tag}: statement が必要")
        ev = r.get("evidence") or []
        if not ev:
            errs.append(f"{tag}: 出典(evidence)のないルールは取り込めない")
        for k in ev:
            if k not in keys:
                errs.append(f"{tag}: evidence {k} が見つからない")
    for i, m in enumerate(doc.get("mentions", [])):
        if m.get("evidence") not in keys:
            errs.append(f"mentions[{i}]: evidence が見つからない")
        if m.get("stance") not in STANCES:
            errs.append(f"mentions[{i}]: stance は {STANCES}")
        if m.get("horizon", "unknown") not in HORIZONS:
            errs.append(f"mentions[{i}]: horizon は {HORIZONS}")
    return errs


def import_doc(store: KnowledgeStore, doc: dict) -> dict[str, int]:
    errs = validate(doc)
    if errs:
        raise ExtractionError("\n".join(errs))
    by = doc.get("extracted_by", "unknown")
    at = doc.get("extracted_at", "")
    sources = {s["video_id"]: s for s in doc.get("sources", [])}

    # 動画一覧を未取得でも取り込めるよう、出典の動画を登録(既存の情報は上書きしない)
    for vid, s in sources.items():
        if not store.video(vid):
            store.upsert_videos([Video(vid, s.get("title", ""), "", s["published_at"], None, "investment")])

    ev_ids: dict[str, str] = {}
    for e in doc.get("evidence", []):
        eid = stable_id("E", e["video_id"], str(e["start_sec"]), e["summary"])
        ev_ids[e["key"]] = eid
        store.add_evidence(eid, e["video_id"], e["start_sec"], e.get("end_sec"), e["summary"],
                           e.get("quote", ""), by, at)
    ev_pub = {e["key"]: sources[e["video_id"]]["published_at"][:10] for e in doc.get("evidence", [])}

    n_rules = n_hyp = 0
    for r in doc.get("rules", []):
        rid = stable_id("R", r["category"], r["statement"])
        effective_from = min(ev_pub[k] for k in r["evidence"])
        store.add_rule(rid, r["category"], r["statement"], effective_from, [ev_ids[k] for k in r["evidence"]],
                       bool(r.get("conflict")), r.get("note", ""))
        n_rules += 1
        for h in r.get("hypotheses", []):
            store.add_hypothesis(stable_id("H", rid, h["description"]), rid, h["description"],
                                 h.get("params", {}), by)
            n_hyp += 1
    for m in doc.get("mentions", []):
        eid = ev_ids[m["evidence"]]
        store.add_mention(stable_id("M", m["code"], eid), m["code"], eid, ev_pub[m["evidence"]],
                          m["stance"], m.get("horizon", "unknown"), m.get("reason", ""))
    store.commit()
    return {"evidence": len(ev_ids), "rules": n_rules, "hypotheses": n_hyp, "mentions": len(doc.get("mentions", []))}


def import_file(store: KnowledgeStore, path: str | Path) -> dict[str, int]:
    with open(path, encoding="utf-8") as fp:
        return import_doc(store, json.load(fp))
