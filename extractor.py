"""HTML からイベント情報（イベント名・応募締切・開催日）をルールベースで抽出する。

LLM は使わない。日本語の採用ページで実際によく使われる表記に絞って
正規表現とキーワード辞書で拾う方針。
"""

from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta

from bs4 import BeautifulSoup, Comment

# 本文とみなさないタグ
_DROP_TAGS = ("script", "style", "noscript", "svg", "iframe", "form",
              "header", "footer", "nav", "select", "template")

# 各行に付いてくる定型ノイズ
_NOISE_LINE = re.compile(
    r"^(?:Cookie|クッキー|プライバシー|個人情報保護方針|サイトマップ|お問い合わせ|"
    r"利用規約|(?:C|Copyright|\(c\)).{0,40}All Rights Reserved).*$",
    re.I,
)

# イベントらしさを示す語
EVENT_KW = re.compile(
    r"(インターンシップ|インターン|オープンカンパニー|仕事体験|職場体験|"
    r"1day|1Day|ワンデー|ワークショップ|会社説明会|説明会|セミナー|"
    r"見学会|座談会|懇談会|イベント|ハッカソン|選考会|キャリアフォーラム|"
    r"ミートアップ|Meetup|エントリー受付|エントリー開始|募集開始|募集要項)",
    re.I,
)

# 締切を示す語
DEADLINE_KW = re.compile(
    r"(応募締切|応募締め切り|エントリー締切|エントリー締め切り|申込締切|申込み締切|"
    r"お申込み締切|受付締切|募集締切|締切|締め切り|〆切|応募期限|エントリー期限|"
    r"申込期限|提出期限|受付終了|募集期間|応募期間|エントリー期間|受付期間|申込期間|"
    r"エントリー受付期間)"
)

# 開催日を示す語
EVENT_DATE_KW = re.compile(r"(開催日時|開催日|実施日時|実施日|開催期間|実施期間|開催|実施)")

# 期間（範囲）を示す記号
RANGE_MARK = re.compile(r"[~〜～\-–—]|から|より")

# 「2026年8月14日」形式
_DATE_KANJI = re.compile(
    r"(?:(?P<y>20\d{2})\s*年\s*)?(?P<m>1[0-2]|0?[1-9])\s*月\s*(?P<d>3[01]|[12]\d|0?[1-9])\s*日"
)
# 「2026/8/14」「2026-08-14」「2026.8.14」形式
_DATE_YMD = re.compile(
    r"(?<!\d)(?P<y>20\d{2})\s*[/\-.]\s*(?P<m>1[0-2]|0?[1-9])\s*[/\-.]\s*(?P<d>3[01]|[12]\d|0?[1-9])(?!\d)"
)
# 「8/14」形式（年なし・スラッシュのみ）
_DATE_MD = re.compile(r"(?<![\d/.\-])(?P<m>1[0-2]|0?[1-9])\s*/\s*(?P<d>3[01]|[12]\d|0?[1-9])(?![\d/])")

# 「2026年8月」のように日を伴わない月。開催時期の表記によく使われる。
_MONTH_ONLY = re.compile(r"(?:(?P<y>20\d{2})\s*年\s*)?(?P<m>1[0-2]|0?[1-9])\s*月(?!\s*\d)")

# 日付の直後に付く時刻「12:00」
_TIME_AFTER = re.compile(r"^\s*(?:\([^)]{0,6}\))?\s*(?:の)?\s*(\d{1,2}\s*[:時]\s*\d{0,2}分?)")

# 日付の直後の「まで」
_UNTIL_AFTER = re.compile(r"^\s*(?:\([^)]{0,6}\))?\s*(?:[\d:時分]{0,8})?\s*(?:まで|迄|必着|締切|締め切り)")


@dataclass
class ExtractedEvent:
    title: str
    deadline: str | None          # ISO 形式 (YYYY-MM-DD)
    deadline_raw: str | None      # ページ上の元表記
    event_date: str | None        # ISO 形式
    event_date_raw: str | None
    snippet: str

    def fingerprint(self, company: str, url: str) -> str:
        norm = re.sub(r"\s+", "", self.title).lower()
        return hashlib.sha1(f"{company}|{url}|{norm}".encode()).hexdigest()


# ---------------------------------------------------------------------------
# HTML → テキスト
# ---------------------------------------------------------------------------

def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(_DROP_TAGS):
        tag.decompose()
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    return normalize_text(soup.get_text("\n"))


def normalize_text(text: str) -> str:
    """NFKC 正規化して全角英数を半角に揃え、空行と定型ノイズを落とす。"""
    text = unicodedata.normalize("NFKC", text).replace("　", " ")
    lines: list[str] = []
    for raw in text.splitlines():
        line = re.sub(r"[ \t]+", " ", raw).strip()
        if not line or _NOISE_LINE.match(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 日付
# ---------------------------------------------------------------------------

@dataclass
class DateHit:
    start: int
    end: int
    iso: str
    raw: str
    year_explicit: bool = True


# 年なしの日付を「昨シーズンの掲載」とみなす上限。これを超えて過去なら翌年と解釈する。
_STALE_LIMIT_DAYS = 120


def _infer_year(month: int, day: int, today: date) -> int:
    """年の記載がない日付の年を推定する。

    採用ページは終了した募集がそのまま残っていることが多い。安易に翌年と解釈すると
    「6月8日」を10か月先の締切として通知してしまうため、まず今年として扱い、
    120日以上前になる場合だけ翌年とみなす。
    """
    for year in (today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today - timedelta(days=_STALE_LIMIT_DAYS):
            return year
    return today.year + 1


def _resolve_year(month: int, day: int, anchor: date | None, today: date) -> int:
    """年の記載がない日付の年を決める。

    anchor（同じブロック内に書かれた開催時期）があれば、締切は開催時期より
    前のはずなので「anchor 以前で最も近い年」を選ぶ。
    「実施期間 2026年8月~9月 / 締め切り 6月15日」を 2027年と誤読しないための処理。
    """
    if anchor is None:
        return _infer_year(month, day, today)
    for year in (anchor.year, anchor.year - 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate <= anchor:
            return year
    return anchor.year


def find_month_anchor(text: str) -> date | None:
    """ブロック内で最初に現れる「年が明記された」日付または月を基準点として返す。"""
    day_hits = [h for h in find_dates(text) if h.year_explicit]
    if day_hits:
        return date.fromisoformat(day_hits[0].iso)
    for m in _MONTH_ONLY.finditer(text):
        if m.group("y"):
            return date(int(m.group("y")), int(m.group("m")), 1)
    return None


def find_dates(text: str, today: date | None = None,
               anchor: date | None = None) -> list[DateHit]:
    """テキスト中の日付をすべて拾い、出現順に返す。"""
    today = today or date.today()
    hits: list[DateHit] = []
    taken: list[tuple[int, int]] = []

    for pattern in (_DATE_KANJI, _DATE_YMD, _DATE_MD):
        for m in pattern.finditer(text):
            if any(s < m.end() and m.start() < e for s, e in taken):
                continue  # すでに別パターンで拾った範囲
            month, day = int(m.group("m")), int(m.group("d"))
            year_group = m.groupdict().get("y")
            explicit = bool(year_group)
            year = int(year_group) if explicit else _resolve_year(month, day, anchor, today)
            try:
                iso = date(year, month, day).isoformat()
            except ValueError:
                continue

            raw = m.group(0)
            end = m.end()
            time_match = _TIME_AFTER.match(text[end:end + 16])
            if time_match:
                raw = f"{raw} {time_match.group(1)}"

            taken.append((m.start(), m.end()))
            hits.append(DateHit(start=m.start(), end=end, iso=iso, raw=raw,
                                year_explicit=explicit))

    hits.sort(key=lambda h: h.start)
    return hits


def _pick_from_window(window: str, today: date, anchor: date | None) -> tuple[str, str] | None:
    """窓の中から代表日付を1つ選ぶ。範囲表記なら終端（＝締切）を採用。"""
    hits = find_dates(window, today, anchor)
    if not hits:
        return None
    if len(hits) >= 2 and RANGE_MARK.search(window[hits[0].end:hits[-1].start]):
        chosen = hits[-1]
    else:
        chosen = hits[0]
    return chosen.iso, chosen.raw


def find_deadline(text: str, today: date | None = None,
                  anchor: date | None = None) -> tuple[str | None, str | None]:
    """「締切」系キーワードの直後、または日付直後の「まで」から締切日を取る。"""
    today = today or date.today()

    for m in DEADLINE_KW.finditer(text):
        window = text[m.end():m.end() + 110]
        # 次の締切キーワードが来たらそこで打ち切る
        nxt = DEADLINE_KW.search(window, 1)
        if nxt:
            window = window[:nxt.start()]
        picked = _pick_from_window(window, today, anchor)
        if picked:
            return picked

    # 「2026年8月20日まで」のように後置されるパターン
    for hit in find_dates(text, today, anchor):
        if _UNTIL_AFTER.match(text[hit.end:hit.end + 20]):
            return hit.iso, hit.raw

    return None, None


def find_event_date(text: str, today: date | None = None) -> tuple[str | None, str | None]:
    """「開催日」「実施期間」系キーワードから開催時期を取る。

    日付が無ければ「2026年8月~9月」のような月単位の表記にフォールバックする。
    窓は締切キーワードの手前で打ち切る（応募締切を開催日として拾わないため）。
    """
    today = today or date.today()
    for m in EVENT_DATE_KW.finditer(text):
        window = text[m.end():m.end() + 60]
        cut = DEADLINE_KW.search(window)
        if cut:
            window = window[:cut.start()]

        hits = find_dates(window, today)
        if hits:
            return hits[0].iso, hits[0].raw

        month = _MONTH_ONLY.search(window)
        if month:
            year = int(month.group("y")) if month.group("y") else today.year
            raw = window[month.start():].strip().splitlines()[0].strip()
            return date(year, int(month.group("m")), 1).isoformat(), raw or month.group(0)
    return None, None


# ---------------------------------------------------------------------------
# イベント抽出
# ---------------------------------------------------------------------------

def _clean_title(line: str) -> str | None:
    # 記号の飾りだけを落とす。「1day」「2028年卒」の先頭数字は残す。
    title = re.sub(r"^[\s\-–—•·・*>|#\[\]]+", "", line)
    title = re.sub(r"^\d{1,2}\s*[.)]\s+", "", title).strip()  # 「1. 」「2) 」形式の箇条書き
    title = re.sub(r"\s{2,}", " ", title)
    if len(title) > 150:
        title = title[:147] + "..."
    # 日付や記号を除いて実質的な中身が残らないものは見出しではない
    residue = re.sub(r"[\d\s/年月日()（）:：~〜～\-–—.]", "", title)
    if len(residue) < 4:
        return None
    if re.fullmatch(r"【[^】]*】", title):  # 「【2Weeks】」だけの行は見出しではない
        return None
    return title


def _looks_like_heading(title: str) -> bool:
    """見出しらしさ。説明文（長い・句点で終わる・※で始まる）を弾く。"""
    if len(title) > 50 or title.startswith(("※", "＊", "注")):
        return False
    return not title.rstrip().endswith(("。", "、", "！", "？"))


def _pick_title(lines: list[str], i: int, floor: int) -> str | None:
    """キーワードが当たった行が説明文の場合、少し上の短い行を見出しとして採用する。

    採用ページでは「見出し → 説明文（ここにインターン等の語が入る）」の順が多く、
    キーワード行をそのまま題名にすると本文の一部が題名になってしまう。
    """
    here = _clean_title(lines[i])
    if here and _looks_like_heading(here):
        return here
    for j in range(i - 1, max(floor, i - 4) - 1, -1):
        candidate = _clean_title(lines[j])
        if candidate and _looks_like_heading(candidate) and len(candidate) >= 4:
            return candidate
    return here


def extract_events(
    lines: list[str],
    focus_indices: set[int] | None = None,
    *,
    today: date | None = None,
    before: int = 2,
    after: int = 6,
    limit: int = 15,
) -> list[ExtractedEvent]:
    """イベントキーワードを含む行を起点に、周辺から日付を拾って組み立てる。

    文脈は「次のイベント見出しの手前」で必ず打ち切る。そうしないと隣の
    イベントの締切を自分のものとして拾ってしまう。

    focus_indices を渡すと、その行を含む文脈のイベントだけを返す（差分検出用）。
    日付が1つも取れない候補は捨てる（ナビゲーションの見出しを除くため）。
    """
    today = today or date.today()
    found: dict[tuple[str, str | None], ExtractedEvent] = {}
    heads = [i for i, line in enumerate(lines) if EVENT_KW.search(line)]

    for pos, i in enumerate(heads):
        # 直後の見出しまでが自分のブロック。直前の見出し以降しか遡らない。
        nxt = heads[pos + 1] if pos + 1 < len(heads) else len(lines)
        prev = heads[pos - 1] if pos >= 1 else -1
        hi = min(len(lines), i + after + 1, nxt)
        # 前に別の見出しがあるなら遡らない。遡ると直前イベントの締切を
        # 自分のものとして拾ってしまう（誤った締切は取りこぼしより有害）。
        lo = i if pos >= 1 else max(0, i - before)

        if focus_indices is not None and not any(j in focus_indices for j in range(lo, hi)):
            continue

        context = "\n".join(lines[lo:hi])
        # 同じブロック内に年つきの開催時期があれば、年なしの締切はそれを基準に解釈する
        anchor = find_month_anchor(context)
        deadline, deadline_raw = find_deadline(context, today, anchor)
        event_date, event_date_raw = find_event_date(context, today)
        if not deadline and not event_date:
            continue

        title = _pick_title(lines, i, max(0, prev + 1))
        if not title:
            continue

        key = (re.sub(r"\s+", "", title).lower(), deadline)
        if key in found:
            continue
        found[key] = ExtractedEvent(
            title=title,
            deadline=deadline,
            deadline_raw=deadline_raw,
            event_date=event_date,
            event_date_raw=event_date_raw,
            snippet=context[:600],
        )

    events = list(found.values())
    # 締切が取れているものを優先して上位だけ通知する
    events.sort(key=lambda e: (e.deadline is None, e.deadline or ""))
    return events[:limit]


# ---------------------------------------------------------------------------
# 差分
# ---------------------------------------------------------------------------

def added_line_indices(old_text: str, new_text: str) -> set[int]:
    """new_text 側で追加・変更された行の index を返す。"""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    added: set[int] = set()
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        if tag in ("insert", "replace"):
            added.update(range(j1, j2))
    return added


def added_lines(old_text: str, new_text: str) -> list[str]:
    new_lines = new_text.splitlines()
    return [new_lines[i] for i in sorted(added_line_indices(old_text, new_text))]
