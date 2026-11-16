"""YouTube Data API v3 で動画一覧(メタデータ)を取得する。字幕は取得しない(公式APIでは他者の字幕は不可)。

必要: 環境変数 YOUTUBE_API_KEY。クォータ: 一覧50本ごとに約2ユニット(約2,500本でも100ユニット程度)。
"""
from __future__ import annotations

import os
import re

import requests

from .knowledge import Video

API = "https://www.googleapis.com/youtube/v3"

# 投資動画の判定キーワード(タイトル・概要欄の冒頭)。タイトルと中身がずれる動画もあるため、
# 最終的な分類は文字起こしを読んだ時点で見直す。
INVEST_WORDS = ("株", "投資", "銘柄", "相場", "日経", "TOPIX", "NISA", "トレード", "決算", "暴落", "うねり",
                "信用取引", "配当", "チャート", "テクニカル", "ファンダメンタル", "利確", "損切り", "ポートフォリオ")


def classify(title: str, description: str) -> str:
    text = title + "\n" + (description or "")[:300]
    hits = sum(1 for w in INVEST_WORDS if w in text)
    if any(w in title for w in INVEST_WORDS) or hits >= 2:
        return "investment"
    return "other"


def parse_duration(iso: str | None) -> int | None:
    """ISO 8601 の PT1H2M3S → 秒。"""
    if not iso:
        return None
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso)
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


class YouTubeClient:
    def __init__(self, api_key: str | None = None, session=None):
        self.api_key = api_key or os.environ.get("YOUTUBE_API_KEY", "")
        if not self.api_key:
            raise RuntimeError("環境変数 YOUTUBE_API_KEY を設定してください")
        self.http = session or requests.Session()

    def _get(self, path: str, **params) -> dict:
        r = self.http.get(f"{API}/{path}", params={**params, "key": self.api_key}, timeout=30)
        r.raise_for_status()
        return r.json()

    def uploads_playlist(self, handle: str) -> str:
        data = self._get("channels", part="contentDetails", forHandle=handle.lstrip("@"))
        items = data.get("items") or []
        if not items:
            raise RuntimeError(f"チャンネル {handle} が見つかりません")
        return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    def list_videos(self, handle: str, max_videos: int | None = None, since: str | None = None) -> list[Video]:
        """新しい順に取得。since(YYYY-MM-DD)より前の動画に達したら止める(毎週の差分取得用)。"""
        playlist = self.uploads_playlist(handle)
        ids: list[str] = []
        token = None
        while True:
            data = self._get("playlistItems", part="contentDetails", playlistId=playlist, maxResults=50,
                             **({"pageToken": token} if token else {}))
            stop = False
            for it in data.get("items", []):
                pub = it["contentDetails"].get("videoPublishedAt", "")
                if since and pub and pub[:10] < since:
                    stop = True
                    break
                ids.append(it["contentDetails"]["videoId"])
            token = data.get("nextPageToken")
            if stop or not token or (max_videos and len(ids) >= max_videos):
                break
        if max_videos:
            ids = ids[:max_videos]
        out: list[Video] = []
        for i in range(0, len(ids), 50):
            data = self._get("videos", part="snippet,contentDetails", id=",".join(ids[i:i + 50]))
            for it in data.get("items", []):
                sn = it["snippet"]
                out.append(Video(it["id"], sn.get("title", ""), sn.get("description", ""), sn.get("publishedAt", ""),
                                 parse_duration(it.get("contentDetails", {}).get("duration")),
                                 classify(sn.get("title", ""), sn.get("description", ""))))
        return out
