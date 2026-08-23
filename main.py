"""新卒採用イベント（インターン等）の監視 & Discord 通知。

使い方:
    python main.py check            # 巡回してDiscordに通知（通常はこれをタスク登録）
    python main.py check --dry-run  # 通知せずコンソールに出力
    python main.py check --only NRI # 特定企業だけ
    python main.py init             # 初回の基準スナップショットを作る（通知しない）
    python main.py verify           # 全URLの到達性チェック
    python main.py list             # 検出済みイベントを締切順に表示
    python main.py test-notify      # Discordへテスト送信
"""

from __future__ import annotations

import argparse
import sys
import unicodedata
from datetime import date

import config
import store
from extractor import (
    added_line_indices,
    content_hash,
    extract_events,
    html_to_text,
)
from fetcher import Fetcher
from notifier import Notifier

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _width(text))


def _has_japanese(text: str) -> bool:
    return any("぀" <= ch <= "ヿ" or "一" <= ch <= "鿿" for ch in text)


def _already_over(event) -> bool:
    """締切が過ぎている、または（締切不明で）開催日が過ぎているイベントか。"""
    today = date.today()
    if event.deadline:
        return date.fromisoformat(event.deadline) < today
    if event.event_date:
        return date.fromisoformat(event.event_date) < today
    return False


def _meaningful_change(added: list[str]) -> bool:
    """数値のゆらぎだけの差分を弾く。日本語を含む行が2行以上あれば「意味のある更新」。"""
    return sum(1 for line in added if _has_japanese(line) and len(line) >= 6) >= 2


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------

def cmd_check(args: argparse.Namespace) -> int:
    settings = config.load_settings(only=args.only)
    if not settings.targets:
        print("監視対象がありません。companies.json を確認してください。")
        return 1

    config.ensure_data_dir()
    notifier = Notifier(
        webhook_url=settings.discord_webhook_url,
        username=settings.discord_username,
        dry_run=args.dry_run,
    )
    fetcher = Fetcher(
        interval_sec=settings.request_interval_sec,
        timeout_sec=settings.timeout_sec,
        respect_robots=settings.respect_robots,
    )

    new_embeds: list[dict] = []
    update_embeds: list[dict] = []
    change_embeds: list[dict] = []
    failures: list[tuple[str, str, str]] = []
    checked = changed = new_count = 0
    notified_fps: list[str] = []

    with store.connect(config.DB_PATH) as conn:
        baseline_only = args.baseline or (
            store.is_first_run(conn) and not config.NOTIFY_ON_FIRST_RUN
        )
        if baseline_only:
            print("初回実行のため、基準スナップショットを作成します（通知しません）。")

        run_id = store.start_run(conn)

        for target in settings.targets:
            checked += 1
            snap = store.get_snapshot(conn, target.key)
            result = fetcher.fetch(
                target.url,
                etag=None if args.force else (snap["etag"] if snap else None),
                last_modified=None if args.force else (snap["last_modified"] if snap else None),
            )
            print(f"[{checked}/{len(settings.targets)}] {target.company} ... ", end="")

            if result.error:
                print(f"NG ({result.error})")
                failures.append((target.company, target.url, result.error))
                store.save_snapshot(
                    conn, key=target.key, company=target.company, url=target.url,
                    content_hash=None, text=None, etag=None, last_modified=None,
                    http_status=result.status, error=result.error,
                )
                continue

            if result.not_modified:
                print("変更なし (304)")
                store.touch_snapshot(conn, target.key, result.status)
                continue

            text = html_to_text(result.html or "")
            digest = content_hash(text)
            old_text = snap["text"] if snap else None

            store.save_snapshot(
                conn, key=target.key, company=target.company, url=target.url,
                content_hash=digest, text=text, etag=result.etag,
                last_modified=result.last_modified, http_status=result.status,
                error=None,
            )

            if snap and snap["content_hash"] == digest:
                print("変更なし")
                continue

            if old_text is None:
                print("初回取得", end="")
                focus = None
                added: list[str] = []
            else:
                changed += 1
                focus = added_line_indices(old_text, text)
                new_lines = text.splitlines()
                added = [new_lines[i] for i in sorted(focus)]
                print(f"更新あり (+{len(added)}行)", end="")

            events = extract_events(text.splitlines(), focus)
            page_new = 0

            for event in events:
                fingerprint = event.fingerprint(target.company, target.url)
                status = store.upsert_event(
                    conn,
                    fingerprint=fingerprint,
                    company=target.company,
                    url=target.url,
                    title=event.title,
                    deadline=event.deadline,
                    event_date=event.event_date,
                    snippet=event.snippet,
                )
                if status == "same" or baseline_only:
                    continue
                # 過年度の掲載が残っているページが多いので、終了済みは通知しない
                if not config.NOTIFY_PAST_DEADLINE and _already_over(event):
                    continue
                embed = notifier.event_embed(
                    company=target.company, url=target.url, title=event.title,
                    deadline_raw=event.deadline_raw, deadline=event.deadline,
                    event_date_raw=event.event_date_raw, snippet=event.snippet,
                    updated=(status == "deadline_updated"),
                )
                if status == "new":
                    new_embeds.append(embed)
                    page_new += 1
                    new_count += 1
                else:
                    update_embeds.append(embed)
                notified_fps.append(fingerprint)

            print(f" / イベント検出 {len(events)}件（新着 {page_new}件）")

            if (not events and added and not baseline_only
                    and config.NOTIFY_UNPARSED_CHANGES and _meaningful_change(added)):
                change_embeds.append(
                    notifier.page_change_embed(
                        company=target.company, url=target.url, added=added
                    )
                )

        # -- 締切リマインド ------------------------------------------------
        reminder_embeds: list[dict] = []
        if not baseline_only:
            today = date.today()
            thresholds = sorted(config.REMIND_DAYS, reverse=True)
            for row in store.events_with_deadline_on_or_after(conn, today.isoformat()):
                days_left = (date.fromisoformat(row["deadline"]) - today).days
                matched = [d for d in thresholds if days_left <= d]
                if not matched:
                    continue
                if all(store.reminder_already_sent(conn, row["fingerprint"], d) for d in matched):
                    continue
                reminder_embeds.append(
                    notifier.reminder_embed(
                        company=row["company"], url=row["url"], title=row["title"],
                        deadline=row["deadline"], days_left=days_left,
                    )
                )
                for d in matched:
                    store.record_reminder(conn, row["fingerprint"], d)

        store.mark_notified(conn, notified_fps)
        store.finish_run(conn, run_id, checked=checked, changed=changed,
                         new_events=new_count, errors=len(failures))

    # -- 通知 ---------------------------------------------------------------
    embeds: list[dict] = []
    embeds += new_embeds + update_embeds + reminder_embeds + change_embeds
    if failures:
        embeds.append(notifier.error_embed(failures))
    if embeds or args.summary:
        summary = notifier.summary_embed(
            checked=checked, changed=changed, new_events=new_count, errors=len(failures)
        )
        embeds.insert(0, summary)

    notifier.send(embeds)

    print(
        f"\n完了: 監視 {checked}件 / 更新 {changed}件 / 新着イベント {new_count}件 / "
        f"締切リマインド {len(reminder_embeds)}件 / エラー {len(failures)}件"
    )
    return 0


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------

def cmd_verify(args: argparse.Namespace) -> int:
    settings = config.load_settings(only=args.only)
    if not settings.targets:
        print("対象がありません。companies.json と --only の指定を確認してください。")
        return 1
    fetcher = Fetcher(
        interval_sec=settings.request_interval_sec,
        timeout_sec=settings.timeout_sec,
        respect_robots=settings.respect_robots,
    )

    name_w = max(_width(t.company) for t in settings.targets) + 2
    print(f"{_pad('企業', name_w)}{_pad('状態', 12)}{_pad('本文字数', 10)}{_pad('候補', 6)}URL")
    print("-" * 110)

    ng: list[str] = []
    thin: list[str] = []

    for target in settings.targets:
        result = fetcher.fetch(target.url)
        if result.error:
            print(f"{_pad(target.company, name_w)}{_pad('NG', 12)}{_pad('-', 10)}{_pad('-', 6)}"
                  f"{target.url}  → {result.error}")
            ng.append(f"{target.company}: {result.error}")
            continue

        text = html_to_text(result.html or "")
        events = extract_events(text.splitlines())
        status = "OK" if len(text) >= 800 else "要確認"
        if len(text) < 800:
            thin.append(f"{target.company}（本文 {len(text)} 字）")
        print(f"{_pad(target.company, name_w)}{_pad(status, 12)}{_pad(str(len(text)), 10)}"
              f"{_pad(str(len(events)), 6)}{result.url}")

    print("\n--- まとめ ---")
    print(f"到達不可 {len(ng)}件")
    for item in ng:
        print(f"  ・{item}")
    print(f"本文が極端に少ない（JavaScript描画の可能性）{len(thin)}件")
    for item in thin:
        print(f"  ・{item}")
    return 0


# ---------------------------------------------------------------------------
# list / test-notify
# ---------------------------------------------------------------------------

def cmd_list(args: argparse.Namespace) -> int:
    config.ensure_data_dir()
    today = date.today()
    with store.connect(config.DB_PATH) as conn:
        rows = store.all_events(conn)

    if not rows:
        print("まだイベントは検出されていません。`python main.py check` を実行してください。")
        return 0

    shown = 0
    for row in rows:
        if row["deadline"]:
            days_left = (date.fromisoformat(row["deadline"]) - today).days
            if args.upcoming and days_left < 0:
                continue
            mark = f"締切 {row['deadline']} (あと{days_left}日)" if days_left >= 0 else \
                   f"締切 {row['deadline']} (終了)"
        else:
            if args.upcoming:
                continue
            mark = "締切 不明"
        shown += 1
        print(f"{_pad(row['company'], 34)}{_pad(mark, 30)}{row['title']}")
        print(f"{' ' * 34}{row['url']}")

    print(f"\n{shown} 件")
    return 0


def cmd_test_notify(args: argparse.Namespace) -> int:
    settings = config.load_settings()
    if not settings.discord_webhook_url:
        print("DISCORD_WEBHOOK_URL が未設定です。.env を作成してください。")
        return 1
    notifier = Notifier(webhook_url=settings.discord_webhook_url,
                        username=settings.discord_username)
    notifier.send([{
        "title": "接続テスト",
        "description": f"就活ウォッチャーの Webhook 設定は正常です。\n"
                       f"監視対象: {len(settings.targets)} ページ",
        "color": 0x2ECC71,
    }])
    print("テスト通知を送信しました。Discord を確認してください。")
    return 0


# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="新卒採用イベント監視 & Discord 通知")
    sub = parser.add_subparsers(dest="command")

    check = sub.add_parser("check", help="巡回して差分から新着イベントを通知")
    check.add_argument("--dry-run", action="store_true", help="通知せず標準出力に表示")
    check.add_argument("--only", help="企業名の部分一致で対象を絞る")
    check.add_argument("--force", action="store_true", help="ETag を無視して必ず再取得")
    check.add_argument("--summary", action="store_true", help="変化がなくても実行サマリを送る")
    check.add_argument("--baseline", action="store_true", help="通知せず基準だけ更新")
    check.set_defaults(func=cmd_check)

    init = sub.add_parser("init", help="基準スナップショットを作成（通知しない）")
    init.add_argument("--only", help="企業名の部分一致で対象を絞る")
    # dry_run=True: 取得エラーもコンソールに出すだけで Discord には送らない
    init.set_defaults(func=cmd_check, dry_run=True, force=True, summary=False, baseline=True)

    verify = sub.add_parser("verify", help="全URLの到達性と本文量をチェック")
    verify.add_argument("--only", help="企業名の部分一致で対象を絞る")
    verify.set_defaults(func=cmd_verify)

    listing = sub.add_parser("list", help="検出済みイベントを締切順に表示")
    listing.add_argument("--upcoming", action="store_true", help="締切が未来のものだけ")
    listing.set_defaults(func=cmd_list)

    test = sub.add_parser("test-notify", help="Discord へテスト送信")
    test.set_defaults(func=cmd_test_notify)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not getattr(args, "command", None):
        args = parser.parse_args(["check"])
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
