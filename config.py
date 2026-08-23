"""設定の読み込み（.env と companies.json）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "watch.db"
COMPANIES_PATH = BASE_DIR / "companies.json"

load_dotenv(BASE_DIR / ".env")

# 締切の何日前にリマインドするか（降順で通知される）
REMIND_DAYS = (14, 7, 3, 1)

# 変更はあったがイベント情報を自動抽出できなかった場合も通知するか
NOTIFY_UNPARSED_CHANGES = True

# 初回実行時は基準スナップショットを作るだけで通知しない
NOTIFY_ON_FIRST_RUN = False

# 締切がすでに過ぎているイベントは通知しない（過年度の掲載を拾うため）
NOTIFY_PAST_DEADLINE = False

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 "
    "ShukatsuWatcher/1.0 (personal job-hunting notifier)"
)


@dataclass
class Target:
    """監視対象の 1 URL。"""

    company: str
    url: str

    @property
    def key(self) -> str:
        return f"{self.company}|{self.url}"


@dataclass
class Settings:
    request_interval_sec: float = 2.5
    timeout_sec: int = 25
    respect_robots: bool = True
    targets: list[Target] = field(default_factory=list)
    discord_webhook_url: str = ""
    discord_username: str = "就活ウォッチャー"


def load_settings(only: str | None = None) -> Settings:
    """companies.json と環境変数から設定を組み立てる。

    only: 企業名の部分一致フィルタ（デバッグ用）。
    """
    raw = json.loads(COMPANIES_PATH.read_text(encoding="utf-8"))
    defaults = raw.get("defaults", {})

    targets: list[Target] = []
    for company in raw.get("companies", []):
        if not company.get("enabled", True):
            continue
        name = company["name"]
        if only and only.lower() not in name.lower():
            continue
        for url in company.get("urls", []):
            targets.append(Target(company=name, url=url))

    return Settings(
        request_interval_sec=float(defaults.get("request_interval_sec", 2.5)),
        timeout_sec=int(defaults.get("timeout_sec", 25)),
        respect_robots=bool(defaults.get("respect_robots", True)),
        targets=targets,
        discord_webhook_url=os.getenv("DISCORD_WEBHOOK_URL", "").strip(),
        discord_username=os.getenv("DISCORD_USERNAME", "就活ウォッチャー").strip(),
    )


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
