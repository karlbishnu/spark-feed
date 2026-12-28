#!/usr/bin/env python3
"""Zero-dependency helper for Antigravity-based spark-feed curation.

Commands:
  python3 validate_post.py history <category>
      Print allowed date range (KST) and recent published posts for deduplication.

  python3 validate_post.py check <category> <markdown_file>
      Validate a generated markdown post against freshness, duplication, and
      (for indicator categories) source-page checks. Exits 0 if valid, 1 if rejected.
"""
import glob
import html
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
FRESHNESS_DAYS = {"ai": 3, "macro": 3, "astrophysics": 7}
DEFAULT_FRESHNESS_DAYS = 3
INDICATOR_CATEGORIES = {"macro"}
HISTORY_LIMIT = 60
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def parse_meta(raw):
    block = re.match(r"\s*---[ \t]*\r?\n(.*?)\r?\n---", raw, re.DOTALL)
    if not block:
        return {}
    meta = {}
    for line in block.group(1).splitlines():
        m = re.match(r"\s*([a-z_]+):\s*(.*?)\s*$", line)
        if m:
            meta[m.group(1)] = m.group(2).strip("\"'").strip()
    return meta


def load_history(category):
    history = []
    for fpath in sorted(glob.glob(f"content/{category}/*.md"), reverse=True):
        with open(fpath, "r", encoding="utf-8-sig") as f:
            meta = parse_meta(f.read())
        if meta:
            history.append(meta)
    return history


def format_history(history):
    if not history:
        return "최근 발행 내역 없음"
    items = []
    for meta in history[:HISTORY_LIMIT]:
        item = f"- 제목: {meta.get('title', '')} | 원문 출처: {meta.get('link', '')}"
        if meta.get("indicator"):
            item += f" | 지표: {meta['indicator']} ({meta.get('period', '')})"
        items.append(item)
    return "\n".join(items)


def normalize_link(link):
    link = re.sub(r"^https?://(www\.)?", "", link.strip().lower())
    link = link.split("#")[0].rstrip("/")
    arxiv = re.match(r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})", link)
    return f"arxiv.org/abs/{arxiv.group(1)}" if arxiv else link


def indicator_key(meta):
    name = re.sub(r"[^a-z0-9]+", "-", meta.get("indicator", "").lower()).strip("-")
    period = meta.get("period", "").strip()
    return (name, period) if name and period else None


def validate_post(content, category, history, start_date, today):
    meta = parse_meta(content)
    if not meta:
        return "Frontmatter가 없거나 형식이 잘못됨"
    if not meta.get("title"):
        return "title 누락"
    link = meta.get("link", "")
    if not re.match(r"https?://", link):
        return f"link가 유효한 URL이 아님: {link!r}"

    try:
        source_date = datetime.strptime(meta.get("source_date", ""), "%Y-%m-%d").date()
    except ValueError:
        return f"source_date 누락 또는 형식 오류: {meta.get('source_date')!r}"
    if not start_date <= source_date <= today:
        return f"원문 발표일 {source_date}이 허용 범위({start_date}~{today}) 밖"

    link_key = normalize_link(link)
    arxiv = re.match(r"arxiv\.org/abs/(\d{4})\.", link_key)
    if arxiv and not start_date.strftime("%y%m") <= arxiv.group(1) <= today.strftime("%y%m"):
        return f"arXiv 번호의 연월({arxiv.group(1)})이 허용 범위 밖"

    if category in INDICATOR_CATEGORIES:
        key = indicator_key(meta)
        if not key:
            return "indicator 또는 period 누락"
        year = re.match(r"(\d{4})-", key[1])
        if not year:
            return f"period 형식 오류: {key[1]!r}"
        if not (today - timedelta(days=180)).year <= int(year.group(1)) <= today.year:
            return f"지표 대상 기간({key[1]})이 너무 오래됐거나 미래임"
        if key in {indicator_key(h) for h in history}:
            return f"이미 발행한 지표: {key[0]} ({key[1]})"
    elif link_key in {normalize_link(h.get("link", "")) for h in history}:
        return f"이미 발행한 링크: {link}"
    return None


def url_years(link):
    years = re.findall(r"(?<!\d)(20\d{2})(?:[01]\d[0-3]\d)?(?!\d)", link)
    years += re.findall(r"(?<!\d)[01]\d[0-3]\d(20\d{2})(?!\d)", link)
    return [int(y) for y in years]


def page_months(text):
    found = re.findall(
        r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?(20\d{2})\b",
        text.lower(),
    )
    return {(int(y), MONTHS.index(m) + 1) for m, y in found}


def check_source_page(meta, today):
    link = meta["link"]
    years = url_years(link)
    if years and max(years) < (today - timedelta(days=180)).year:
        return f"링크가 과거 자료를 가리킴: {link}"

    try:
        req = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0 (compatible; feed-link-check)"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            if "html" not in resp.headers.get("Content-Type", ""):
                print(f"참고: HTML이 아니어서 원문 날짜 확인 생략: {link}")
                return None
            raw = resp.read(2_000_000).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return f"링크가 존재하지 않음(HTTP {e.code}): {link}"
        print(f"참고: HTTP {e.code}로 원문 날짜 확인 불가: {link}")
        return None
    except Exception as e:
        print(f"참고: 원문 날짜 확인 불가 ({e}): {link}")
        return None

    text = re.sub(r"(?s)<(script|style)\b.*?</\1>|<[^>]+>", " ", raw)
    months = page_months(re.sub(r"\s+", " ", html.unescape(text)))
    if not months:
        print(f"참고: 페이지에 날짜가 없어 원문 날짜 확인 불가: {link}")
        return None
    expected = {tuple(map(int, meta["source_date"].split("-")[:2]))}
    monthly = re.match(r"(\d{4})-(\d{2})", meta.get("period", ""))
    if monthly:
        expected.add((int(monthly.group(1)), int(monthly.group(2))))
    if not months & expected:
        return f"원문 페이지에서 해당 발표 시기를 찾을 수 없음: {link}"
    return None


def main():
    if len(sys.argv) < 3:
        print(__doc__.strip(), file=sys.stderr)
        sys.exit(2)

    cmd = sys.argv[1]
    category = sys.argv[2].strip().lower()
    now = datetime.now(KST)
    today = now.date()
    start_date = today - timedelta(days=FRESHNESS_DAYS.get(category, DEFAULT_FRESHNESS_DAYS))

    if cmd == "history":
        history = load_history(category)
        print(f"today: {today.isoformat()}")
        print(f"now_iso: {now.isoformat()}")
        print(f"start_date: {start_date.isoformat()}")
        print(f"indicator_category: {category in INDICATOR_CATEGORIES}")
        print("--- history ---")
        print(format_history(history))
        return

    if cmd == "check":
        if len(sys.argv) < 4:
            print("사용법: python3 validate_post.py check <category> <markdown_file>", file=sys.stderr)
            sys.exit(2)
        fpath = sys.argv[3]
        if not os.path.exists(fpath):
            print(f"REJECTED: 파일 없음: {fpath}")
            sys.exit(1)
        with open(fpath, "r", encoding="utf-8-sig") as f:
            content = f.read()
        history = load_history(category)
        # Don't collide with the candidate file itself if it's already in content/<category>/
        norm_target = os.path.abspath(fpath)
        filtered_history = []
        for hpath in sorted(glob.glob(f"content/{category}/*.md"), reverse=True):
            if os.path.abspath(hpath) == norm_target:
                continue
            with open(hpath, "r", encoding="utf-8-sig") as f:
                meta = parse_meta(f.read())
            if meta:
                filtered_history.append(meta)
        reason = validate_post(content, category, filtered_history, start_date, today)
        if not reason and category in INDICATOR_CATEGORIES:
            reason = check_source_page(parse_meta(content), today)
        if reason:
            print(f"REJECTED: {reason}")
            sys.exit(1)
        print("OK")
        return

    print(f"알 수 없는 명령: {cmd}", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
