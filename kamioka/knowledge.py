"""知識DB(SQLite)。動画・発言(evidence)・銘柄言及・ルール・AI仮説を出典付きで保存する。

層の分け方:
  evidence    動画の該当箇所の要約と短い引用(動画ID + 秒)
  rules       本人が明言したルール(stated)。1つ以上の evidence に紐づく
  hypotheses  AIがルールを機械的な条件に置き換えた仮説(inferred)。数値は検証で決める
承認(status='approved')されたルール・仮説だけが採点に使われる。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
  video_id TEXT PRIMARY KEY, title TEXT, description TEXT, published_at TEXT,
  duration_s INTEGER, category TEXT, fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS sources (
  source_id TEXT PRIMARY KEY, kind TEXT, title TEXT, url TEXT, published_at TEXT
);
CREATE TABLE IF NOT EXISTS evidence (
  evidence_id TEXT PRIMARY KEY, video_id TEXT, source_id TEXT, start_sec INTEGER, end_sec INTEGER,
  page TEXT, summary TEXT, quote TEXT, entered_by TEXT, extracted_at TEXT
);
CREATE TABLE IF NOT EXISTS mentions (
  mention_id TEXT PRIMARY KEY, code TEXT, evidence_id TEXT, mentioned_at TEXT,
  stance TEXT, horizon TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS rules (
  rule_id TEXT PRIMARY KEY, category TEXT, statement TEXT, effective_from TEXT,
  status TEXT DEFAULT 'pending', conflict INTEGER DEFAULT 0, note TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS rule_evidence (
  rule_id TEXT, evidence_id TEXT, PRIMARY KEY (rule_id, evidence_id)
);
CREATE TABLE IF NOT EXISTS hypotheses (
  hyp_id TEXT PRIMARY KEY, rule_id TEXT, description TEXT, params_json TEXT,
  version INTEGER DEFAULT 1, status TEXT DEFAULT 'pending', created_by TEXT, updated_at TEXT
);
"""

STATUSES = ("pending", "approved", "rejected")
CATEGORIES = ("エントリー", "利確", "損切り", "相場観", "資金管理", "銘柄選定", "心構え", "その他")


def stable_id(prefix: str, *parts: str) -> str:
    h = hashlib.sha1("\x1f".join(parts).encode("utf-8")).hexdigest()[:8]
    return f"{prefix}{h}"


def video_url(video_id: str, start_sec: int | None = None) -> str:
    return f"https://youtu.be/{video_id}" + (f"?t={start_sec}" if start_sec else "")


def fmt_sec(sec: int | None) -> str:
    if sec is None:
        return "-"
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@dataclass
class Video:
    video_id: str
    title: str
    description: str
    published_at: str  # ISO 8601
    duration_s: int | None = None
    category: str = "unknown"  # investment / other / unknown


class KnowledgeStore:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # --- videos
    def upsert_videos(self, videos: list[Video]) -> int:
        now = datetime.now().isoformat(timespec="seconds")
        self.db.executemany(
            "INSERT INTO videos VALUES (?,?,?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET "
            "title=excluded.title, description=excluded.description, published_at=excluded.published_at, "
            "duration_s=excluded.duration_s, category=excluded.category, fetched_at=excluded.fetched_at",
            [(v.video_id, v.title, v.description, v.published_at, v.duration_s, v.category, now) for v in videos])
        self.db.commit()
        return len(videos)

    def video(self, video_id: str):
        return self.db.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()

    def queue(self, limit: int = 30, category: str = "investment") -> list[sqlite3.Row]:
        """発言をまだ取り込んでいない動画(新しい順)。Chrome拡張での処理待ち一覧。"""
        return self.db.execute(
            "SELECT * FROM videos v WHERE category=? AND NOT EXISTS "
            "(SELECT 1 FROM evidence e WHERE e.video_id=v.video_id) ORDER BY published_at DESC LIMIT ?",
            (category, limit)).fetchall()

    # --- evidence / rules / hypotheses
    def add_evidence(self, evidence_id: str, video_id: str | None, start_sec, end_sec, summary: str,
                     quote: str, entered_by: str, extracted_at: str, source_id: str | None = None, page=None):
        self.db.execute("INSERT OR REPLACE INTO evidence VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (evidence_id, video_id, source_id, start_sec, end_sec, page, summary, quote,
                         entered_by, extracted_at))

    def add_rule(self, rule_id: str, category: str, statement: str, effective_from: str,
                 evidence_ids: list[str], conflict: bool = False, note: str = ""):
        """既存ルールは承認状態を保ったまま、出典を追加・有効開始日を早い方に更新する。"""
        now = datetime.now().isoformat(timespec="seconds")
        row = self.db.execute("SELECT effective_from FROM rules WHERE rule_id=?", (rule_id,)).fetchone()
        if row:
            eff = min(row["effective_from"] or effective_from, effective_from)
            self.db.execute("UPDATE rules SET effective_from=?, conflict=MAX(conflict, ?), note=?, updated_at=? "
                            "WHERE rule_id=?", (eff, int(conflict), note, now, rule_id))
        else:
            self.db.execute("INSERT INTO rules VALUES (?,?,?,?,?,?,?,?)",
                            (rule_id, category, statement, effective_from, "pending", int(conflict), note, now))
        self.db.executemany("INSERT OR IGNORE INTO rule_evidence VALUES (?,?)",
                            [(rule_id, e) for e in evidence_ids])

    def add_hypothesis(self, hyp_id: str, rule_id: str, description: str, params: dict, created_by: str):
        now = datetime.now().isoformat(timespec="seconds")
        self.db.execute("INSERT OR IGNORE INTO hypotheses (hyp_id, rule_id, description, params_json, "
                        "created_by, updated_at) VALUES (?,?,?,?,?,?)",
                        (hyp_id, rule_id, description, json.dumps(params, ensure_ascii=False), created_by, now))

    def add_mention(self, mention_id: str, code: str, evidence_id: str, mentioned_at: str,
                    stance: str, horizon: str, reason: str):
        self.db.execute("INSERT OR REPLACE INTO mentions VALUES (?,?,?,?,?,?,?)",
                        (mention_id, code, evidence_id, mentioned_at, stance, horizon, reason))

    def commit(self):
        self.db.commit()

    def set_status(self, table: str, item_id: str, status: str) -> bool:
        if status not in STATUSES:
            raise ValueError(f"status は {STATUSES} のいずれか")
        key = {"rules": "rule_id", "hypotheses": "hyp_id"}[table]
        cur = self.db.execute(f"UPDATE {table} SET status=?, updated_at=? WHERE {key}=?",
                              (status, datetime.now().isoformat(timespec="seconds"), item_id))
        self.db.commit()
        return cur.rowcount == 1

    def rules(self, status: str | None = None) -> list[sqlite3.Row]:
        q, args = "SELECT * FROM rules", ()
        if status:
            q, args = q + " WHERE status=?", (status,)
        return self.db.execute(q + " ORDER BY category, effective_from", args).fetchall()

    def rule_evidence(self, rule_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT e.*, v.title, v.published_at FROM rule_evidence re JOIN evidence e USING (evidence_id) "
            "LEFT JOIN videos v ON v.video_id = e.video_id WHERE re.rule_id=? ORDER BY v.published_at, e.start_sec",
            (rule_id,)).fetchall()

    def hypotheses(self, rule_id: str | None = None, status: str | None = None) -> list[sqlite3.Row]:
        q, conds, args = "SELECT * FROM hypotheses", [], []
        if rule_id:
            conds.append("rule_id=?"); args.append(rule_id)
        if status:
            conds.append("status=?"); args.append(status)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        return self.db.execute(q, args).fetchall()

    def active_hypotheses(self, as_of: date, respect_effective_from: bool = True) -> list[sqlite3.Row]:
        """採点に使える仮説: 仮説もルールも承認済みで、(既定では)判断日より前に公開された動画が根拠のもの。

        respect_effective_from=False は「全期間に適用する版」のバックテスト用(設計書の比較用)。
        """
        q = ("SELECT h.*, r.statement, r.effective_from FROM hypotheses h JOIN rules r USING (rule_id) "
             "WHERE h.status='approved' AND r.status='approved'")
        args: list = []
        if respect_effective_from:
            q += " AND r.effective_from < ?"
            args.append(as_of.isoformat())
        return self.db.execute(q, args).fetchall()

    def counts(self) -> dict[str, int]:
        out = {}
        for t in ("videos", "evidence", "rules", "hypotheses", "mentions"):
            out[t] = self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        out["rules_approved"] = self.db.execute("SELECT COUNT(*) FROM rules WHERE status='approved'").fetchone()[0]
        return out
