"""J-Quants API V2 の株価プロバイダ(stock_predictor.market_data.MarketDataProvider 互換)。

認証: ダッシュボードで発行した APIキーを環境変数 JQUANTS_API_KEY に設定(ヘッダ x-api-key)。
仕様: https://jpx-jquants.com/spec/eq-bars-daily , https://jpx-jquants.com/ja/spec/migration-v1-v2
毎日の仮想売買には遅延のない有料プランが必要(無料プランは約12週間遅れ)。
"""
from __future__ import annotations

import os
import sys
import time
from datetime import date

import pandas as pd
import requests

from stock_predictor.market_data import COLUMNS, MarketDataProvider

BASE = "https://api.jquants.com/v2"


def to_jq_code(ticker: str) -> str:
    """'7203.T' / '7203' → '7203'(4桁指定も可)。"""
    return ticker.split(".")[0]


class JQuantsClient:
    def __init__(self, api_key: str | None = None, session=None, timeout: float = 120, retries: int = 5,
                 backoff: float = 5, sleep=time.sleep):
        self.timeout, self.retries, self.backoff, self.sleep = timeout, retries, backoff, sleep
        if not api_key:
            from .envfile import load_env
            load_env()
        # 貼り付けで混ざった改行・空白・引用符を取り除く(GitHub の Secret に改行が入っていると送信できない)
        self.api_key = "".join((api_key or os.environ.get("JQUANTS_API_KEY", "")).split()).strip("\"'")
        if not self.api_key:
            raise RuntimeError("APIキーがありません。python -m kamioka setup で入力してください")
        self.http = session or requests.Session()

    def get_all(self, path: str, **params) -> list[dict]:
        rows: list[dict] = []
        key = None
        while True:
            q = {**params, **({"pagination_key": key} if key else {})}
            body = self._request(path, q)
            rows.extend(body.get("data", []))
            key = body.get("pagination_key")
            if not key:
                return rows

    def _request(self, path: str, q: dict) -> dict:
        """1ページ分を取得。タイムアウト・通信エラー・429・5xx は待ってやり直す(最大 retries 回、待ち時間は倍々)。"""
        for attempt in range(self.retries + 1):
            try:
                r = self.http.get(f"{BASE}{path}", params=q, headers={"x-api-key": self.api_key}, timeout=self.timeout)
                status = getattr(r, "status_code", 200)
                if status == 429 or status >= 500:
                    raise requests.exceptions.HTTPError(f"HTTP {status}", response=r)
                r.raise_for_status()
                return r.json()
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, requests.exceptions.HTTPError) as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                retryable = status is None or status == 429 or status >= 500
                if not retryable or attempt == self.retries:
                    raise
                wait = self.backoff * (2 ** attempt)
                print(f"  J-Quants の応答待ちでエラー({type(e).__name__})。{wait:.0f}秒後にやり直します"
                      f"({attempt + 1}/{self.retries})", file=sys.stderr)
                self.sleep(wait)
        raise RuntimeError("unreachable")


def bars_to_frame(rows: list[dict], adjusted: bool = True) -> pd.DataFrame:
    """V2 の日足 → index=date, 列=Open/High/Low/Close/Volume(既定は分割調整済み)。"""
    if not rows:
        return pd.DataFrame(columns=COLUMNS)
    src = ["AdjO", "AdjH", "AdjL", "AdjC", "AdjVo"] if adjusted else ["O", "H", "L", "C", "Vo"]
    df = pd.DataFrame(rows)
    out = df[src].rename(columns=dict(zip(src, COLUMNS))).apply(pd.to_numeric, errors="coerce")
    if "Va" in df:
        out["Turnover"] = pd.to_numeric(df["Va"], errors="coerce")
    out.index = pd.to_datetime(df["Date"]).dt.date
    # 売買不成立日(四本値が空)は除外
    return out.dropna(subset=["Close"]).sort_index()


class JQuantsProvider(MarketDataProvider):
    def __init__(self, client: JQuantsClient | None = None):
        self.client = client or JQuantsClient()
        self._cache: dict[str, pd.DataFrame] = {}

    def daily(self, ticker: str, start: date, end: date) -> pd.DataFrame:
        code = to_jq_code(ticker)
        df = self._cache.get(code)
        if df is None or df.empty or df.index.min() > start or df.index.max() < end:
            rows = self.client.get_all("/equities/bars/daily", code=code, **{"from": start.isoformat(),
                                                                                "to": end.isoformat()})
            df = bars_to_frame(rows)
            self._cache[code] = df
        return df[(df.index >= start) & (df.index <= end)]

    def topix(self, start: date, end: date) -> pd.Series:
        rows = self.client.get_all("/indices/bars/daily/topix", **{"from": start.isoformat(), "to": end.isoformat()})
        if not rows:
            return pd.Series(dtype=float)
        df = pd.DataFrame(rows)
        s = pd.to_numeric(df["C"], errors="coerce")
        s.index = pd.to_datetime(df["Date"]).dt.date
        return s.sort_index()
