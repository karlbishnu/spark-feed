import glob
import html
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from google import genai
from google.genai import types
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

# 1. 구글 드라이브에서 _topics.md 읽기
def get_topics_config():
    sa_info = json.loads(os.environ["GCP_SA_KEY"])
    raw_folder_id = os.environ["DRIVE_FOLDER_ID"].strip().strip('"').strip("'")
    if "drive.google.com" in raw_folder_id:
        m = re.search(r'folders/([a-zA-Z0-9_-]+)', raw_folder_id)
        folder_id = m.group(1) if m else raw_folder_id
    else:
        folder_id = raw_folder_id.split("?")[0]

    creds = service_account.Credentials.from_service_account_info(
        sa_info, scopes=["https://www.googleapis.com/auth/drive.readonly"]
    )
    service = build("drive", "v3", credentials=creds)

    res = service.files().list(
        q=f"'{folder_id}' in parents and name = '_topics.md' and trashed = false",
        fields="files(id, mimeType)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True
    ).execute()
    files = res.get("files", [])
    if not files:
        raise FileNotFoundError("Google Drive의 spark-feed 폴더에서 _topics.md를 찾을 수 없습니다.")

    f_id = files[0]["id"]
    mime = files[0]["mimeType"]
    if mime == "application/vnd.google-apps.document":
        req = service.files().export_media(fileId=f_id, mimeType="text/plain")
    else:
        req = service.files().get_media(fileId=f_id, supportsAllDrives=True)

    fh = io.BytesIO()
    downloader = MediaIoBaseDownload(fh, req)
    done = False
    while not done:
        _, done = downloader.next_chunk()

    return fh.getvalue().decode("utf-8")

# 2. _topics.md에서 카테고리 블록 파싱
def parse_categories(topics_text):
    categories = {}
    sections = re.split(r'\n(?=##\s+)', topics_text)
    for sec in sections:
        header_match = re.match(r'##\s+(?:\d+\.\s*)?([a-zA-Z0-9_-]+)', sec)
        if header_match:
            slug = header_match.group(1).strip().lower()
            categories[slug] = sec.strip()
    return categories

# 카테고리별 최신성 허용 기간(일). 목록에 없는 카테고리는 기본값 적용
FRESHNESS_DAYS = {"ai": 3, "macro": 3, "astrophysics": 7}
DEFAULT_FRESHNESS_DAYS = 3
# 같은 URL에 매번 새 지표가 게시되어, 링크 대신 지표명+대상 기간으로 중복을 판별하는 카테고리
INDICATOR_CATEGORIES = {"macro"}
# 프롬프트에 보여줄 최근 발행 글 수 (코드 검증은 전체 발행 글과 대조)
HISTORY_LIMIT = 60
NO_UPDATE = "NO_UPDATE"

# 3. 기존 발행 글 메타데이터 추출 (중복 배제용)
def parse_meta(raw):
    """Frontmatter의 각 항목을 문자열로 추출 (Frontmatter가 없으면 빈 dict)"""
    block = re.match(r'\s*---[ \t]*\r?\n(.*?)\r?\n---', raw, re.DOTALL)
    if not block:
        return {}
    meta = {}
    for line in block.group(1).splitlines():
        m = re.match(r'\s*([a-z_]+):\s*(.*?)\s*$', line)
        if m:
            meta[m.group(1)] = m.group(2).strip('"\'').strip()
    return meta

def load_history(category):
    """발행 글 전체의 메타데이터를 최신순으로 반환"""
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

# 4. 저장 전 검증 (최신성 + 중복)
def normalize_link(link):
    link = re.sub(r'^https?://(www\.)?', '', link.strip().lower())
    link = link.split("#")[0].rstrip("/")
    arxiv = re.match(r'arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})', link)
    return f"arxiv.org/abs/{arxiv.group(1)}" if arxiv else link

def indicator_key(meta):
    name = re.sub(r'[^a-z0-9]+', '-', meta.get("indicator", "").lower()).strip("-")
    period = meta.get("period", "").strip()
    return (name, period) if name and period else None

def validate_post(content, category, history, start_date, today):
    """저장하면 안 되는 이유를 반환. 문제가 없으면 None"""
    meta = parse_meta(content)
    if not meta:
        return "Frontmatter가 없거나 형식이 잘못됨"
    if not meta.get("title"):
        return "title 누락"
    link = meta.get("link", "")
    if not re.match(r'https?://', link):
        return f"link가 유효한 URL이 아님: {link!r}"

    try:
        source_date = datetime.strptime(meta.get("source_date", ""), "%Y-%m-%d").date()
    except ValueError:
        return f"source_date 누락 또는 형식 오류: {meta.get('source_date')!r}"
    if not start_date <= source_date <= today:
        return f"원문 발표일 {source_date}이 허용 범위({start_date}~{today}) 밖"

    # arXiv 번호(YYMM.NNNNN)는 모델이 적은 날짜와 무관하게 게시 연월을 알려줌
    link_key = normalize_link(link)
    arxiv = re.match(r'arxiv\.org/abs/(\d{4})\.', link_key)
    if arxiv and not start_date.strftime("%y%m") <= arxiv.group(1) <= today.strftime("%y%m"):
        return f"arXiv 번호의 연월({arxiv.group(1)})이 허용 범위 밖"

    if category in INDICATOR_CATEGORIES:
        key = indicator_key(meta)
        if not key:
            return "indicator 또는 period 누락"
        # 발표일을 잘못 적었더라도 1~2년 전 지표는 대상 기간의 연도로 걸러냄
        year = re.match(r'(\d{4})-', key[1])
        if not year:
            return f"period 형식 오류: {key[1]!r}"
        if not (today - timedelta(days=180)).year <= int(year.group(1)) <= today.year:
            return f"지표 대상 기간({key[1]})이 너무 오래됐거나 미래임"
        if key in {indicator_key(h) for h in history}:
            return f"이미 발행한 지표: {key[0]} ({key[1]})"
    elif link_key in {normalize_link(h.get("link", "")) for h in history}:
        return f"이미 발행한 링크: {link}"
    return None

MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]

def url_years(link):
    """URL에 적힌 연도 추출 (/2024/, -2024-, 20241218, 11152024 형태)"""
    years = re.findall(r'(?<!\d)(20\d{2})(?:[01]\d[0-3]\d)?(?!\d)', link)
    years += re.findall(r'(?<!\d)[01]\d[0-3]\d(20\d{2})(?!\d)', link)
    return [int(y) for y in years]

def page_months(text):
    """페이지에 나오는 'November 2026', 'Dec. 23, 2026' 형태의 (연, 월) 집합"""
    found = re.findall(
        r'\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?:\d{1,2},?\s+)?(20\d{2})\b',
        text.lower())
    return {(int(y), MONTHS.index(m) + 1) for m, y in found}

def check_source_page(meta, today):
    """원문 링크를 열어 해당 발표가 실제로 있는지 확인. 문제가 있으면 이유를 반환"""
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
        # BLS, 노동부 등은 자동 접속을 차단(403)하므로 확인 불가로만 처리
        print(f"참고: HTTP {e.code}로 원문 날짜 확인 불가: {link}")
        return None
    except Exception as e:
        print(f"참고: 원문 날짜 확인 불가 ({e}): {link}")
        return None

    text = re.sub(r'(?s)<(script|style)\b.*?</\1>|<[^>]+>', ' ', raw)
    months = page_months(re.sub(r'\s+', ' ', html.unescape(text)))
    if not months:
        print(f"참고: 페이지에 날짜가 없어 원문 날짜 확인 불가: {link}")
        return None
    expected = {tuple(map(int, meta["source_date"].split("-")[:2]))}
    monthly = re.match(r'(\d{4})-(\d{2})', meta.get("period", ""))
    if monthly:
        expected.add((int(monthly.group(1)), int(monthly.group(2))))
    if not months & expected:
        return f"원문 페이지에서 해당 발표 시기를 찾을 수 없음: {link}"
    return None

def log_grounding(resp, category):
    """모델이 실제로 검색했는지 확인할 수 있도록 검색어와 출처 수를 기록"""
    candidates = resp.candidates or []
    gm = candidates[0].grounding_metadata if candidates else None
    queries = (gm.web_search_queries if gm else None) or []
    chunks = (gm.grounding_chunks if gm else None) or []
    if queries or chunks:
        print(f"[{category}] 검색어 {len(queries)}개, 출처 {len(chunks)}개: {queries}")
    else:
        print(f"경고 [{category}]: 검색 근거 없음 (모델이 검색 없이 작성했을 수 있음)")

# 5. Gemini 3.8 Flash 호출 (Search Grounding + 최신성·중복 배제 프롬프트)
def build_prompt(category, rules, history, now, start_date):
    today_str = now.strftime("%Y-%m-%d")

    system_instruction = f"""당신은 테크 및 학술 동향 전문 큐레이터입니다.
사용자가 지정한 카테고리와 규칙에 맞춰, 지정된 기간에 발표된 가장 중요하고 권위 있는 1차 정보(논문, 지표, 모델 릴리즈)를 웹 검색으로 조사하여 마크다운 문서를 작성합니다.
오래된 자료를 새 소식처럼 발행하는 것이 가장 큰 실패입니다. 조건에 맞는 자료가 없으면 {NO_UPDATE}가 올바른 답입니다.

[작성 규칙]
1. 최상단은 반드시 규격에 맞는 YAML Frontmatter로 시작할 것 (각 항목 줄바꿈 필수).
2. Feedly RSS 호환을 위해 LaTeX($...$, \\approx 등) 문법을 절대 쓰지 말고, 유니코드 기호(≈, ±, M☉, ΛCDM 등)로 작성할 것.
3. 모든 수치는 검색으로 확인한 값만 쓰고, 확인하지 못한 값은 추정하지 말고 "-"로 표기할 것.
4. 거시경제 등 시각화가 필요한 경우 QuickChart 이미지를 본문에 포함하되, 차트의 모든 값을 검색으로 확인한 경우에만 넣을 것. c= 뒤의 값은 전체를 퍼센트 인코딩할 것 (공백은 %20, %는 %25)."""

    link_rule = ""
    if category in INDICATOR_CATEGORIES:
        link_rule = f"""

[원문 링크 규칙]
- link를 열었을 때 본문에서 다룬 바로 그 발표가 보여야 합니다. {now.year}년 이전의 같은 지표 발표문을 링크하지 마세요.
- 해당 회차의 고정 페이지(URL에 발표 연월이나 날짜가 있는 보도자료)를 우선 사용하세요. 기관 첫 화면, 지표 소개 페이지, 목록 페이지는 쓰지 마세요.
- 고정 페이지를 찾지 못한 경우에만 최신 발표가 게시되는 공식 페이지(current 등)를 쓰고, 지금 그 페이지의 내용이 본문과 같은 회차인지 확인하세요.
- URL의 날짜 부분을 추측해 만들지 말고, 검색 결과에 실제로 나온 URL만 쓰세요."""
        dedupe_rule = """위 목록과 지표 및 대상 기간이 모두 같은 발표는 선정하지 마세요. 같은 지표라도 대상 기간이 새로우면 선정할 수 있습니다."""
        extra_meta = """
indicator: "<지표의 영문 소문자 식별자. 예: us-cpi, us-ppi, us-pce, us-jobless-claims. 위 목록에 같은 지표가 있으면 그 식별자를 그대로 사용. 잠정치·확정치가 따로 발표되면 -prelim, -final을 붙임>"
period: "<지표의 대상 기간. 월간 YYYY-MM, 분기 YYYY-Q1, 주간은 해당 주 종료일 YYYY-MM-DD, 회의는 종료일 YYYY-MM-DD>\""""
    else:
        dedupe_rule = """위 목록의 논문, 모델, 출처 URL과 같거나 실질적으로 같은 이슈는 다시 선정하지 마세요. 출처 URL만 다른 같은 논문이나 모델도 중복입니다."""
        extra_meta = ""

    prompt = f"""[요청 카테고리: {category}]
[오늘 날짜: {today_str}]

[최신성 기준: 최우선이며 아래 세부 카테고리 규칙과 충돌하면 이 기준을 따름]
- 원문 최초 발표일이 {start_date}부터 {today_str} 사이인 자료만 선정하세요. 논문은 최초 제출일(v1), 모델은 최초 공개일, 지표는 해당 수치의 발표일이 기준입니다.
- 올해는 {now.year}년입니다. 검색어에 연도와 월을 포함하고, 검색 결과에서 발표일의 연도까지 확인하세요. 기억하고 있는 정보에 의존하지 마세요.
- 이후의 수정본, 재조명, 다운로드 순위 상승은 새 발표가 아닙니다.
- 조건에 맞고 아직 다루지 않은 자료가 없으면 다른 설명 없이 {NO_UPDATE}만 출력하세요.

[이미 발행한 글 목록]
{format_history(history)}

[중복 배제]
{dedupe_rule}{link_rule}

[세부 카테고리 규칙: 작성 지시문이며, 규칙의 제목이나 항목(이름, 검색 소스 등)을 본문에 출력하지 말 것]
<category_rules>
{rules}
</category_rules>

[필수 메타데이터 서식]
---
category: {category}
title: "<핵심 요약 제목>"
date: {now.isoformat()}
link: "<실제 원문 출처 URL>"
source_date: "<검색으로 확인한 원문 최초 발표일 YYYY-MM-DD>"{extra_meta}
---

[주의] 코드 블록(```markdown ... ```)으로 전체를 감싸지 말고 마크다운 본문을 바로 출력하세요."""
    return system_instruction, prompt

def generate_post(client, category, rules, history, now, start_date, rejected=None):
    system_instruction, prompt = build_prompt(category, rules, history, now, start_date)
    if rejected:
        prompt += f"\n\n[재작성 요청] 직전 결과는 다음 이유로 반려되었습니다: {rejected}\n이 문제가 없는 다른 자료나 링크로 다시 작성하고, 없으면 {NO_UPDATE}만 출력하세요."
    resp = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=[{"google_search": {}}],
            temperature=0.2,
        )
    )
    log_grounding(resp, category)
    content = (resp.text or "").strip()
    content = re.sub(r'^```(?:markdown)?\s*', '', content)
    # 여는 코드 블록이 있었을 때만 닫는 쪽도 제거 (본문 끝의 정상 코드 블록 보존)
    if content != (resp.text or "").strip():
        content = re.sub(r'\s*```$', '', content)
    return content

def main():
    topics_text = get_topics_config()
    categories = parse_categories(topics_text)
    if not categories:
        print("경고: _topics.md에서 파싱된 카테고리가 없습니다.")
        return

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    for i, (cat, rules) in enumerate(categories.items()):
        if i > 0:
            # 다음 카테고리 호출 전 10초 대기 (순간 트래픽 RPM 초과 방어)
            time.sleep(10)
        print(f"[{cat}] 리서치 및 요약 생성 시작...")
        try:
            now = datetime.now(timezone(timedelta(hours=9)))
            today = now.date()
            start_date = today - timedelta(days=FRESHNESS_DAYS.get(cat, DEFAULT_FRESHNESS_DAYS))
            history = load_history(cat)

            # 반려되면 이유를 알려주고 한 번만 다시 시도
            reason = None
            for attempt in range(2):
                if attempt > 0:
                    print(f"재시도 [{cat}]: {reason}")
                    time.sleep(10)
                content = generate_post(client, cat, rules, history, now, start_date, rejected=reason)
                if content.strip("`*. \n") == NO_UPDATE:
                    reason = "기간 내 새 소식 없음"
                    break
                reason = validate_post(content, cat, history, start_date, today)
                if not reason and cat in INDICATOR_CATEGORIES:
                    reason = check_source_page(parse_meta(content), today)
                if not reason:
                    break
            if reason:
                print(f"건너뜀 [{cat}]: {reason}")
                continue

            target_dir = f"content/{cat}"
            os.makedirs(target_dir, exist_ok=True)
            target_path = f"{target_dir}/{today}-{cat}.md"

            with open(target_path, "w", encoding="utf-8") as f:
                f.write(content)
            print(f"성공: {target_path}")
        except Exception as e:
            print(f"실패 [{cat}]: {e}")

if __name__ == "__main__":
    main()
