"""APIキーを .env ファイル(リポジトリ直下、.gitignore 済み)に保存し、起動時に自動で読む。

`python -m kamioka setup` でキーを聞いて保存する。環境変数が既にあればそちらを優先する。
"""
from __future__ import annotations

import os
from pathlib import Path

ENV_FILE = Path(".env")


def load_env(path: Path = ENV_FILE) -> None:
    """.env の KEY=VALUE を、まだ設定されていない環境変数として読み込む。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def save_key(name: str, value: str, path: Path = ENV_FILE) -> None:
    """.env の name を value に置き換える(無ければ追加)。他の行はそのまま残す。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    lines = [x for x in lines if not x.strip().startswith(f"{name}=")]
    lines.append(f"{name}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)  # 自分だけ読めるようにする(Windows では無視される)
    except OSError:
        pass
    os.environ[name] = value
