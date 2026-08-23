"""Discord Webhook への通知。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date

import requests

# Discord の埋め込み上限
MAX_TITLE = 256
MAX_DESC = 4096
MAX_FIELD_VALUE = 1024
EMBEDS_PER_MESSAGE = 5

COLOR_NEW = 0x2ECC71        # 緑：新着イベント
COLOR_UPDATED = 0x3498DB    # 青：締切の更新
COLOR_SOON = 0xE67E22       # 橙：締切が近い
COLOR_URGENT = 0xE74C3C     # 赤：締切間近／エラー
COLOR_INFO = 0x95A5A6       # 灰：ページ更新のみ


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


@dataclass
class Notifier:
    webhook_url: str
    username: str = "就活ウォッチャー"
    dry_run: bool = False

    # -- 埋め込みの組み立て ------------------------------------------------
    def event_embed(self, *, company: str, url: str, title: str,
                    deadline_raw: str | None, deadline: str | None,
                    event_date_raw: str | None, snippet: str,
                    updated: bool = False) -> dict:
        lines = []
        if deadline:
            left = (date.fromisoformat(deadline) - date.today()).days
            suffix = f"（あと{left}日）" if left >= 0 else "（締切済み）"
            lines.append(f"**応募締切**　{deadline_raw or deadline}{suffix}")
        if event_date_raw:
            lines.append(f"**開催日**　　{event_date_raw}")
        lines.append(f"**掲載元**　　{url}")
        if snippet:
            lines.append("")
            lines.append("```\n" + _cut(snippet, 700) + "\n```")

        return {
            "title": _cut(("【締切更新】" if updated else "") + title, MAX_TITLE),
            "url": url,
            "description": _cut("\n".join(lines), MAX_DESC),
            "color": COLOR_UPDATED if updated else COLOR_NEW,
            "author": {"name": company},
        }

    def reminder_embed(self, *, company: str, url: str, title: str,
                       deadline: str, days_left: int) -> dict:
        return {
            "title": _cut(f"⏰ 締切まであと{days_left}日：{title}", MAX_TITLE),
            "url": url,
            "description": f"**応募締切**　{deadline}\n**掲載元**　　{url}",
            "color": COLOR_URGENT if days_left <= 3 else COLOR_SOON,
            "author": {"name": company},
        }

    def page_change_embed(self, *, company: str, url: str, added: list[str]) -> dict:
        body = "\n".join(f"+ {line}" for line in added[:15])
        return {
            "title": _cut(f"{company} の採用ページが更新されました", MAX_TITLE),
            "url": url,
            "description": _cut(
                f"イベント情報の自動抽出はできませんでした。内容を直接ご確認ください。\n"
                f"{url}\n\n```diff\n{_cut(body, 900)}\n```",
                MAX_DESC,
            ),
            "color": COLOR_INFO,
            "author": {"name": company},
        }

    def error_embed(self, failures: list[tuple[str, str, str]]) -> dict:
        body = "\n".join(f"・{company}：{err}\n　{url}" for company, url, err in failures[:20])
        return {
            "title": f"取得に失敗したページ {len(failures)} 件",
            "description": _cut(body, MAX_DESC),
            "color": COLOR_URGENT,
        }

    def summary_embed(self, *, checked: int, changed: int, new_events: int,
                      errors: int) -> dict:
        return {
            "title": f"チェック完了 — {date.today().isoformat()}",
            "description": (
                f"監視ページ **{checked}** 件／更新 **{changed}** 件／"
                f"新着イベント **{new_events}** 件／エラー **{errors}** 件"
            ),
            "color": COLOR_INFO,
        }

    # -- 送信 --------------------------------------------------------------
    def send(self, embeds: list[dict]) -> None:
        if not embeds:
            return
        if self.dry_run or not self.webhook_url:
            for embed in embeds:
                print(f"\n--- [{embed.get('author', {}).get('name', '-')}] "
                      f"{embed.get('title', '')}")
                print(embed.get("description", ""))
            if not self.webhook_url and not self.dry_run:
                print("\n[警告] DISCORD_WEBHOOK_URL が未設定のため、通知は送信されていません。")
            return

        for i in range(0, len(embeds), EMBEDS_PER_MESSAGE):
            self._post({
                "username": self.username,
                "embeds": embeds[i:i + EMBEDS_PER_MESSAGE],
            })

    def _post(self, payload: dict) -> None:
        for attempt in range(4):
            try:
                resp = requests.post(self.webhook_url, json=payload, timeout=20)
            except requests.RequestException as exc:
                print(f"[通知エラー] {exc}")
                time.sleep(2 * (attempt + 1))
                continue

            if resp.status_code == 429:
                retry_after = 1.0
                try:
                    retry_after = float(resp.json().get("retry_after", 1))
                except ValueError:
                    pass
                time.sleep(min(retry_after, 10) + 0.5)
                continue

            if resp.status_code >= 400:
                print(f"[通知エラー] HTTP {resp.status_code}: {resp.text[:300]}")
                return

            time.sleep(0.7)  # Webhook のレート制限に配慮
            return
