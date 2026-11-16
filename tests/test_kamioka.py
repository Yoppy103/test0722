import copy
import json
from datetime import date
from pathlib import Path

import pytest

from kamioka import cli
from kamioka.extraction import ExtractionError, import_doc, validate
from kamioka.jquants import JQuantsClient, JQuantsProvider, bars_to_frame
from kamioka.knowledge import KnowledgeStore, fmt_sec, video_url
from kamioka.youtube import YouTubeClient, classify, parse_duration

TRIAL = Path(__file__).parent.parent / "kamioka" / "data" / "trial_extraction_2026-11-16.json"


@pytest.fixture
def doc():
    return json.loads(TRIAL.read_text(encoding="utf-8"))


@pytest.fixture
def store():
    return KnowledgeStore(":memory:")


# ---------- extraction
def test_trial_file_is_valid_and_imports(doc, store):
    assert validate(doc) == []
    n = import_doc(store, doc)
    assert n["rules"] == 16 and n["evidence"] == 25
    assert store.counts()["rules"] == 16
    assert all(r["status"] == "pending" for r in store.rules())


def test_import_is_idempotent_and_keeps_approval(doc, store):
    import_doc(store, doc)
    rid = store.rules()[0]["rule_id"]
    store.set_status("rules", rid, "approved")
    import_doc(store, doc)
    assert store.counts()["rules"] == 16
    assert [r for r in store.rules() if r["rule_id"] == rid][0]["status"] == "approved"


def test_effective_from_is_earliest_source_publish_date(doc, store):
    import_doc(store, doc)
    margin = [r for r in store.rules() if r["statement"] == "信用取引の扱い"][0]
    assert margin["effective_from"] == "2026-06-03"  # 6月動画(C)が最も早い
    assert margin["conflict"] == 1


def test_rejects_rule_without_evidence_and_long_quote(doc):
    bad = copy.deepcopy(doc)
    bad["rules"][0]["evidence"] = []
    bad["evidence"][0]["quote"] = "あ" * 81
    errs = validate(bad)
    assert any("出典" in e for e in errs)
    assert any("80文字" in e for e in errs)
    with pytest.raises(ExtractionError):
        import_doc(KnowledgeStore(":memory:"), bad)


def test_rejects_unknown_evidence_key_and_category(doc):
    bad = copy.deepcopy(doc)
    bad["rules"][0]["evidence"] = ["Z-0:00"]
    bad["rules"][1]["category"] = "なんとなく"
    errs = validate(bad)
    assert any("Z-0:00" in e for e in errs) and any("category" in e for e in errs)


def test_active_hypotheses_respect_publish_date(doc, store):
    import_doc(store, doc)
    for r in store.rules():
        store.set_status("rules", r["rule_id"], "approved")
    for h in store.hypotheses():
        store.set_status("hypotheses", h["hyp_id"], "approved")
    before = store.active_hypotheses(date(2026, 6, 1))
    after = store.active_hypotheses(date(2026, 12, 1))
    assert before == [] and len(after) == len(store.hypotheses())
    assert len(store.active_hypotheses(date(2020, 1, 1), respect_effective_from=False)) == len(after)


def test_rejected_hypothesis_is_not_active(doc, store):
    import_doc(store, doc)
    h = store.hypotheses()[0]
    store.set_status("rules", h["rule_id"], "approved")
    store.set_status("hypotheses", h["hyp_id"], "rejected")
    assert all(x["hyp_id"] != h["hyp_id"] for x in store.active_hypotheses(date(2027, 1, 1)))


def test_queue_lists_unprocessed_investment_videos(doc, store):
    from kamioka.knowledge import Video
    store.upsert_videos([Video("new1", "日本株の押し目", "", "2026-11-10", 900, "investment"),
                         Video("biz1", "営業のコツ", "", "2026-11-11", 900, "other")])
    import_doc(store, doc)
    assert [v["video_id"] for v in store.queue()] == ["new1"]


# ---------- helpers
def test_time_and_url_helpers():
    assert fmt_sec(704) == "11:44" and fmt_sec(3725) == "1:02:05"
    assert video_url("abc", 704) == "https://youtu.be/abc?t=704"
    assert parse_duration("PT1H2M3S") == 3723 and parse_duration("PT45S") == 45


def test_classify():
    assert classify("【1/30相場戦略】好決算の罠", "") == "investment"
    assert classify("最強の朝習慣", "仕事術について") == "other"


# ---------- YouTube client (HTTP はモック)
class FakeResp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class FakeYouTube:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, params))
        if url.endswith("/channels"):
            return FakeResp({"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
        if url.endswith("/playlistItems"):
            if not params.get("pageToken"):
                return FakeResp({"items": [{"contentDetails": {"videoId": "v1", "videoPublishedAt": "2026-11-10T00:00:00Z"}}],
                                 "nextPageToken": "p2"})
            return FakeResp({"items": [{"contentDetails": {"videoId": "v2", "videoPublishedAt": "2026-10-01T00:00:00Z"}}]})
        if url.endswith("/videos"):
            ids = params["id"].split(",")
            titles = {"v1": "株で勝つルール", "v2": "最強の朝習慣"}
            return FakeResp({"items": [{"id": i, "snippet": {"title": titles[i], "description": "",
                                                             "publishedAt": "2026-11-10T00:00:00Z"},
                                        "contentDetails": {"duration": "PT20M"}} for i in ids]})
        raise AssertionError(url)


def test_youtube_list_videos_paginates_and_stops_at_since():
    http = FakeYouTube()
    vids = YouTubeClient("k", http).list_videos("@kamioka01")
    assert [v.video_id for v in vids] == ["v1", "v2"]
    assert vids[0].category == "investment" and vids[1].category == "other" and vids[0].duration_s == 1200
    vids = YouTubeClient("k", FakeYouTube()).list_videos("@kamioka01", since="2026-11-01")
    assert [v.video_id for v in vids] == ["v1"]


# ---------- J-Quants (HTTP はモック)
ROWS = [
    {"Date": "2026-11-13", "Code": "72030", "O": 3000, "H": 3050, "L": 2990, "C": 3040, "Vo": 1000, "Va": 3.0e6,
     "AdjFactor": 1.0, "AdjO": 3000, "AdjH": 3050, "AdjL": 2990, "AdjC": 3040, "AdjVo": 1000},
    {"Date": "2026-11-12", "Code": "72030", "O": None, "H": None, "L": None, "C": None, "Vo": 0, "Va": 0,
     "AdjFactor": 1.0, "AdjO": None, "AdjH": None, "AdjL": None, "AdjC": None, "AdjVo": 0},
]


class FakeJQ:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params), headers))
        if "pagination_key" not in params:
            return FakeResp({"data": ROWS[:1], "pagination_key": "k2"})
        return FakeResp({"data": ROWS[1:]})


def test_bars_to_frame_uses_adjusted_and_drops_no_trade_days():
    df = bars_to_frame(ROWS)
    assert list(df.columns[:5]) == ["Open", "High", "Low", "Close", "Volume"]
    assert len(df) == 1 and df.index[0] == date(2026, 11, 13) and df["Close"].iloc[0] == 3040


def test_jquants_provider_paginates_with_api_key_header():
    http = FakeJQ()
    p = JQuantsProvider(JQuantsClient("secret", http))
    df = p.daily("7203.T", date(2026, 11, 1), date(2026, 11, 14))
    assert len(df) == 1 and len(http.calls) == 2
    url, params, headers = http.calls[0]
    assert url.endswith("/v2/equities/bars/daily") and params["code"] == "7203"
    assert headers == {"x-api-key": "secret"}
    assert http.calls[1][1]["pagination_key"] == "k2"


def test_missing_keys_raise(monkeypatch):
    monkeypatch.delenv("JQUANTS_API_KEY", raising=False)
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        JQuantsClient()
    with pytest.raises(RuntimeError):
        YouTubeClient()


# ---------- CLI
def test_cli_import_rules_approve(tmp_path, capsys):
    db = str(tmp_path / "k.db")
    assert cli.main(["--db", db, "import", str(TRIAL)]) == 0
    assert cli.main(["--db", db, "rules", "--status", "pending"]) == 0
    out = capsys.readouterr().out
    rid = [l.split()[0] for l in out.splitlines() if l.startswith("R")][0]
    assert cli.main(["--db", db, "approve", rid]) == 0
    assert cli.main(["--db", db, "show", rid]) == 0
    out = capsys.readouterr().out
    assert "[approved]" in out and "https://youtu.be/" in out
    assert cli.main(["--db", db, "status"]) == 0
    assert "承認 1" in capsys.readouterr().out
