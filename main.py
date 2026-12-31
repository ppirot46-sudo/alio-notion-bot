import os
import io
import re
import time
import json
import socket
import zipfile
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urljoin
from datetime import datetime, timedelta, timezone
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from google import genai
from google.genai import types

# ==========================================
# 1. 사용자 설정 영역
# ==========================================
RAW_ALIO_KEY = os.environ["ALIO_API_KEY"].strip()
DECODED_ALIO_KEY = unquote(RAW_ALIO_KEY)
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()
NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip()
NOTION_DB_ID = os.environ["NOTION_DB_ID"].strip()

BASE_DOMAIN = "https://opendata.alio.go.kr"
ALIO_LIST_URL = f"{BASE_DOMAIN}/new/v1/recruit/list.do"
ALIO_DETAIL_URL = f"{BASE_DOMAIN}/new/v1/recruit/detail.do"
JOB_ALIO_WEB = "https://job.alio.go.kr"

# 서버 혼잡(503) 시 순차 우회할 무료 Gemini 모델 목록
GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.5-flash",
    "gemini-2.5-flash-lite",
]

# 2차 AI(Gemini) 정밀 판별 조건 (추가 직종 기준 반영)
MY_CRITERIA = """
공고의 상세 내용과 첨부파일을 읽고 아래 기준에 따라 '적합', '부분적합', '부적합' 중 하나로 판정하라.

[공통 절대 제외 조건 - 아래에 해당하면 무조건 '부적합']
1. 근무지에 '서울'(또는 전국/수도권/지역무관)이 전혀 없고 지방 근무만 명시된 공고
2. 신입 지원이 불가능하고 경력직만 뽑는 공고
3. 아래 허용 직렬이 단 하나도 없고, 제외 직종만 채용하는 공고
   - 제외 직종: 기술직(토목·건축·전기·기계·화공·환경 등 엔지니어링), 시설직·시설관리·건물관리, 기능직(미화·경비·운전·조리 등), 교수직·교원직, 의사직·간호직·약무직·보건직·위생직, 별정직, 정보처리기사/보안/SW·백엔드 개발이 필수인 순수 개발 전산직, 석·박사 학위 필수 전문연구직, 변호사·회계사 등 전문자격증 필수 전문직
4. 전체 모집 인원이 장애인, 보훈/국가유공자, 저소득층, 자립준비청년 등 '사회형평성(제한경쟁) 채용'으로만 구성된 공고
5. 전체 모집 인원이 '고졸(고교졸업자)' 제한 채용으로만 구성된 공고

[1순위: '적합' 판정 기준]
- 위의 제외 조건에 해당하지 않으면서, 일반 대졸(또는 학력무관) 신입이 지원 가능한 아래 직렬이 하나라도 포함된 일반모집 공고:
  ① 일반·행정·경영·사무·관리 계열: 일반직, 행정직, 일반행정, 경영직, 경영지원, 사무직, 사무행정, 관리직(시설관리 제외), 기획/관리, 인사·총무·재무·회계, 사업관리·사업운영, 교육·홍보 등 문과/상경계 공통 직렬
  ② 통계·조사·데이터·AI기획 계열: 조사직, 통계직, 데이터분석·데이터기획, 디지털 전환(DX)·AI 서비스 운영/기획 ('기타' 직종으로 분류된 조사·통계·데이터 통합공고 포함. 단, 개발자 자격증이나 공학 전공 필수 개발 직군은 제외)
- 기술직·보건직·고졸전형 등이 함께 올라온 통합 공고라도, 위 ① 또는 ②에 해당하는 일반모집 분야가 포함되어 있으면 '적합'으로 판정.

[2순위: '부분적합' 판정 기준]
- 서울 근무 + 신입 지원 가능 + 일반모집 조건은 충족했으나, 아래 중 하나에 해당하는 경우:
  ① 고용형태가 정규직이 아닌 '계약직'(단기 계약직·위촉직·체험형 인턴 등)이거나, 특정 전공 학점·학위가 필수 요건으로 걸린 경우
  ② '공무직'·'운영직' 중 사무·사업지원·자료관리·안내/운영지원 직무 (미화·경비·시설·운전·조리 등 단순 기능직은 제외)
  ③ '연구직' 중 석·박사 필수가 아닌 학사급(또는 학력무관) 위촉연구원·조사원·연구보조원 (통계·조사·정책 분석 분야)
  ④ '전산직'·'전문직' 중 개발·면허·전문자격증 필수가 아닌 데이터 분석·AI 활용·통계·기획 직무
  ⑤ '상담직' 중 단순 외주 콜센터/도급이 아닌 공공기관 직접 채용 대민 민원·고객상담·안내 직무 (reason 맨 앞에 '[상담/민원] ' 표기)
  ⑥ 공고 본문에 "붙임 참조", "공고문 참조"라고만 적혀 있고 첨부파일 본문이 비어 있어 세부 직렬/자격을 확신할 수 없는 공개채용·일반직·행정·사무 공고 (절대로 '부적합'으로 버리지 말 것)

[표기 및 우대사항 규칙]
- 청년인턴(체험형/채용형) 공고인 경우 reason 맨 앞에 반드시 '[청년인턴] '을 붙일 것.
- '부분적합'인 경우 어떤 세부 조건/직종 기준 때문에 1순위가 아닌지 reason에 명확히 적을 것.
- 우대사항에 '사회조사분석사 2급', 'ADsP', 통계·데이터 분석(R/Python/SPSS), AI·OCR·디지털 활용, 고객응대·행사운영·자료관리 경험 관련 내용이 있으면 summary에 강조할 것.
"""

# ==========================================
# 2. 초기화 및 공통 유틸리티
# ==========================================
gemini_client = genai.Client(api_key=GEMINI_KEY)
KST = timezone(timedelta(hours=9))

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

ALIO_WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": f"{JOB_ALIO_WEB}/recruit.do",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
}

SKIP_FILE_WORDS = (
    "응시원서", "입사지원서", "지원서", "제출서류", "반환청구서",
    "개인정보", "동의서", "서약서", "목록표", "양식", "서식",
    "자기소개서", "자소서", "체크리스트", "위임장", "확인서",
)
KEEP_ZIP_WORDS = ("공고", "직무", "채용", "안내", "기술서")
BAD_INST_WORDS = {
    "기관명", "채용기관", "소속기관", "상세정보", "채용정보", "잡알리오",
    "알리오", "공유", "공유하기", "인쇄", "목록", "닫기", "구분", "전체",
}
BAD_TITLE_WORDS = {
    "채용정보", "채용공고", "공고상세", "상세보기", "보기", "바로가기",
    "목록", "첨부파일", "알림", "잡알리오", "alio", "job-alio",
    "검색", "로그인", "공지사항", "채용일정", "공고내용", "채용개요",
}
SEOUL_ALLOWED_KEYWORDS = (
    "서울", "전국", "전지역", "수도권", "지역무관", "제한없음",
    "본사", "본원", "미정", "기타", "R3010",
)


def check_dns(host: str) -> str:
    try:
        ip = socket.gethostbyname(host)
        return f"DNS정상({ip})"
    except Exception as e:
        return f"DNS실패({type(e).__name__})"


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    headers: dict | None = None,
    data: dict | None = None,
    params: dict | None = None,
    json_body: dict | None = None,
    timeout: tuple[int, int] = (25, 40),
    retries: int = 3,
    label: str = "",
) -> requests.Response:
    """ConnectTimeout/ReadTimeout/ConnectionError 발생 시 대기 후 재시도"""
    last_exc = None
    waits = [5, 12, 20]
    for attempt in range(retries):
        try:
            req_headers = dict(headers) if headers else None
            if attempt > 0:
                req_headers = {**(req_headers or {}), "Connection": "close"}
            if method.upper() == "POST":
                return session.post(url, headers=req_headers, data=data, params=params, json=json_body, timeout=timeout)
            return session.get(url, headers=req_headers, params=params, timeout=timeout)
        except (
            requests.exceptions.ConnectTimeout,
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectionError,
        ) as e:
            last_exc = e
            if attempt < retries - 1:
                wait_sec = waits[min(attempt, len(waits) - 1)]
                print(f"[{label or url}] 연결 지연({type(e).__name__}) -> {wait_sec}초 대기 후 재시도 ({attempt + 2}/{retries})")
                time.sleep(wait_sec)
    raise last_exc


def fix_encoding(resp: requests.Response) -> str:
    if resp.encoding and resp.encoding.lower() in ("iso-8859-1", "latin-1"):
        resp.encoding = "utf-8"
    return resp.text


def collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def norm_key(text: str) -> str:
    return re.sub(r"[\s:：·•※\-\[\]()]+", "", str(text or ""))


def clean_text_without_badges(el) -> str:
    if el is None:
        return ""
    frag = BeautifulSoup(str(el), "html.parser")
    badge_re = re.compile(r"\b(badge|icon|ico|dday|d-day|new|state|status|blind|sr-only|hide|hidden|skip)\b", re.I)
    for tag in frag.find_all(["img", "svg", "button", "i"]):
        tag.decompose()
    for tag in list(frag.find_all(True)):
        if tag.attrs is None:
            continue
        cls = " ".join(tag.get("class") or [])
        if cls and badge_re.search(cls):
            tag.decompose()
    return collapse_ws(frag.get_text(" ", strip=True))


def is_valid_date_str(date_str: str) -> bool:
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except Exception:
        return False


def extract_all_dates(text: str) -> list[str]:
    if not text:
        return []
    matches = []
    full_pattern = re.compile(
        r"(20[2-3]\d)\s*(?:년|[./-])\s*(0?[1-9]|1[0-2])\s*(?:월|[./-])\s*(0?[1-9]|[12]\d|3[01])(?:\s*일)?"
    )
    for m in full_pattern.finditer(text):
        cand = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
        if is_valid_date_str(cand):
            matches.append((m.start(), m.end(), cand))

    if not matches:
        short_y_pattern = re.compile(
            r"(?<![0-9.])'?(2[4-9]|3[0-5])\s*[./-]\s*(0?[1-9]|1[0-2])\s*[./-]\s*(0?[1-9]|[12]\d|3[01])(?!\d)"
        )
        for m in short_y_pattern.finditer(text):
            cand = f"{2000 + int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            if is_valid_date_str(cand):
                matches.append((m.start(), m.end(), cand))

    if not matches:
        return []

    dates = [r[2] for r in matches]
    if len(matches) == 1:
        tail = text[matches[0][1]:matches[0][1] + 40]
        m_tail = re.search(
            r"[~～\-–]\s*(0?[1-9]|1[0-2])\s*(?:월|[./-])\s*(0?[1-9]|[12]\d|3[01])(?:\s*일)?(?!\d)",
            tail,
        )
        if m_tail:
            base_y, base_m = int(dates[0][:4]), int(dates[0][5:7])
            end_m, end_d = int(m_tail.group(1)), int(m_tail.group(2))
            end_y = base_y + 1 if end_m < base_m else base_y
            cand = f"{end_y:04d}-{end_m:02d}-{end_d:02d}"
            if is_valid_date_str(cand):
                dates.append(cand)
    return dates


def format_date(raw_date: str):
    if not raw_date:
        return None
    dates = extract_all_dates(str(raw_date))
    if dates:
        return dates[0]
    digits = "".join(ch for ch in str(raw_date) if ch.isdigit())
    if len(digits) >= 8:
        cand = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
        if is_valid_date_str(cand):
            return cand
    return None


def parse_period_or_deadline(text: str, is_deadline_only: bool = False) -> tuple[str, str]:
    if not text:
        return "", ""
    dates = extract_all_dates(text)
    if not dates:
        return "", ""
    if len(dates) >= 2:
        return dates[0], dates[-1]
    single = dates[0]
    if is_deadline_only or re.search(r"^[~～]\s*|\b마감\b|\b까지\b", text.strip()):
        return "", single
    return single, ""


def is_closed_state(state_text: str) -> bool:
    t = collapse_ws(state_text)
    if not t:
        return False
    if any(w in t for w in ("마감임박", "진행", "접수중", "모집중", "D-", "d-")):
        return False
    return t == "마감" or any(w in t for w in ("접수마감", "채용마감", "공고마감", "종료"))


def to_multi_select(raw_str: str) -> list:
    if not raw_str:
        return []
    parts = re.split(r"[,/]", str(raw_str))
    seen = set()
    out = []
    for part in parts:
        clean = collapse_ws(part)[:90]
        if clean and clean not in seen:
            seen.add(clean)
            out.append({"name": clean})
    return out


# ==========================================
# 3. 노션 연동 함수
# ==========================================
def query_notion_db(payload: dict) -> dict:
    resp = requests.post(
        f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query",
        headers=NOTION_HEADERS,
        json=payload,
        timeout=20,
    )
    if not resp.ok:
        print("노션 DB 조회 오류 상세:", resp.text)
        resp.raise_for_status()
    return resp.json()


def create_notion_page(payload: dict) -> dict:
    resp = requests.post(
        "https://api.notion.com/v1/pages",
        headers=NOTION_HEADERS,
        json=payload,
        timeout=20,
    )
    if not resp.ok:
        print("노션 페이지 생성 오류 상세:", resp.text)
        resp.raise_for_status()
    return resp.json()


def preload_existing_ids() -> set[str]:
    existing = set()
    cursor = None
    while True:
        payload = {
            "filter": {"property": "공고 ID", "rich_text": {"is_not_empty": True}},
            "page_size": 100,
        }
        if cursor:
            payload["start_cursor"] = cursor
        res = query_notion_db(payload)
        for page in res.get("results", []):
            rt = page.get("properties", {}).get("공고 ID", {}).get("rich_text", [])
            nid = "".join(t.get("plain_text", "") for t in rt).strip()
            if nid:
                existing.add(nid)
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    return existing


# ==========================================
# 4. 잡알리오 오픈 API (연결 불가 시 빠른 웹 전환)
# ==========================================
def xml_to_dict_list(xml_text: str) -> list:
    items = []
    try:
        root = ET.fromstring(xml_text)
        for node in root.iter():
            tag = node.tag.split("}")[-1]
            if tag in ("item", "result", "row", "data") and len(list(node)) > 2:
                row = {}
                for child in node:
                    row[child.tag.split("}")[-1]] = (child.text or "").strip()
                if any(k in row for k in ("recrutPblntSn", "recrutPbancTtl", "instNm")):
                    items.append(row)
    except Exception:
        pass
    return items


def find_item_list(obj) -> list:
    if isinstance(obj, list):
        return obj if (obj and isinstance(obj[0], dict)) else []
    if isinstance(obj, dict):
        if any(k in obj for k in ("recrutPblntSn", "recrutPbancTtl", "instNm", "files", "aplyQlfcCn")):
            return [obj]
        for key in ("result", "list", "data", "items", "item", "body", "response"):
            if key in obj:
                found = find_item_list(obj[key])
                if found:
                    return found
        for val in obj.values():
            found = find_item_list(val)
            if found:
                return found
    return []


def call_alio_post(url: str, base_payload: dict) -> tuple[list, str]:
    payload = {**base_payload, "serviceKey": DECODED_ALIO_KEY, "type": "json", "resultType": "json"}
    headers = {
        "Accept": "application/json, application/xml, text/xml, */*",
        "User-Agent": "Mozilla/5.0",
        "serviceKey": DECODED_ALIO_KEY,
    }
    last_log = ""
    attempts = [
        ("json", {"json": payload}),
        ("form", {"data": payload}),
        ("params", {"params": payload}),
    ]
    for mode, kwargs in attempts:
        try:
            resp = requests.post(url, headers=headers, timeout=(15, 25), **kwargs)
            text = resp.text.strip()
            if resp.status_code != 200:
                last_log = f"[{mode}] HTTP {resp.status_code}"
                continue
            if text.startswith("<"):
                xml_items = xml_to_dict_list(text)
                if xml_items:
                    return xml_items, "OK(XML)"
                last_log = f"[{mode}] XML 빈 응답"
                continue
            data = resp.json()
            if str(data.get("resultCode")) == "5" or "TIMEOUT" in str(data.get("resultMsgEng", "")):
                return [], "API 서버 타임아웃(웹 수집 전환)"
            items = find_item_list(data)
            if items:
                return items, "OK(JSON)"
            last_log = f"[{mode}] 빈 결과({data.get('resultMsg', '')})"
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as e:
            # TCP 연결 자체가 안 되면 나머지 전송 방식도 모두 막히므로 즉시 웹 전환
            return [], f"API 예외({type(e).__name__}, {check_dns('opendata.alio.go.kr')})"
        except Exception as e:
            last_log = f"[{mode}] 예외({type(e).__name__})"
    return [], last_log


# ==========================================
# 5. 잡알리오 공식 웹 수집 & 상세 파싱 강화
# ==========================================
def extract_notice_id(href: str, onclick: str) -> str:
    combined = f"{href or ''} {onclick or ''}"
    m = re.search(r"recruitview\.do\?(?:[^\"'\s]*&)?idx=(\d{4,10})", combined, re.I)
    if m:
        return m.group(1)
    m = re.search(r"(?:fnDetail|fn_detail|goView|goDetail|fn_view|fnView|viewDetail)\s*\(\s*['\"]?(\d{4,10})", combined, re.I)
    if m:
        return m.group(1)
    return ""


def map_table_headers(table) -> dict[str, int]:
    mapping = {}
    header_tr = None
    thead = table.find("thead")
    if thead:
        header_tr = thead.find("tr")
    if not header_tr:
        for tr in table.find_all("tr")[:2]:
            if tr.find("th"):
                header_tr = tr
                break
    if not header_tr:
        return mapping

    ths = header_tr.find_all(["th", "td"], recursive=False)
    for idx, th in enumerate(ths):
        k = norm_key(th.get_text(" ", strip=True))
        if "기관" in k and "inst" not in mapping:
            mapping["inst"] = idx
        elif any(w in k for w in ("공고명", "채용제목", "제목")) and "title" not in mapping:
            mapping["title"] = idx
        elif any(w in k for w in ("근무지", "근무지역", "지역")) and "rgn" not in mapping:
            mapping["rgn"] = idx
        elif "고용형태" in k and "hire" not in mapping:
            mapping["hire"] = idx
        elif any(w in k for w in ("채용구분", "경력")) and "rec" not in mapping:
            mapping["rec"] = idx
        elif any(w in k for w in ("채용분야", "직무", "ncs", "NCS")) and "ncs" not in mapping:
            mapping["ncs"] = idx
        elif any(w in k for w in ("등록일", "공고일", "게시일", "작성일")) and "reg" not in mapping:
            mapping["reg"] = idx
        elif any(w in k for w in ("상태", "진행", "현황")) and "state" not in mapping:
            mapping["state"] = idx
        elif any(w in k for w in ("마감", "종료일")) and "end" not in mapping:
            mapping["end"] = idx
        elif any(w in k for w in ("접수기간", "채용기간", "공고기간", "기간")) and "period" not in mapping:
            mapping["period"] = idx
    return mapping


def is_valid_inst(text: str) -> bool:
    t = collapse_ws(text)
    if not t or len(t) < 2 or len(t) > 50:
        return False
    if norm_key(t) in BAD_INST_WORDS or t in BAD_INST_WORDS:
        return False
    if re.fullmatch(r"[\d.\-/~: ]+", t):
        return False
    return True


def is_valid_title(text: str, inst: str = "") -> bool:
    t = collapse_ws(text)
    if not t or len(t) < 3:
        return False
    if t.lower() in BAD_TITLE_WORDS or norm_key(t) in BAD_TITLE_WORDS:
        return False
    if inst and t == inst:
        return False
    if t.startswith("잡알리오 공고 "):
        return False
    return True


def parse_list_page(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    rows = []
    seen_on_page = set()
    header_cache = {}

    for el in soup.find_all(["a", "tr"]):
        href = el.get("href") or ""
        onclick = el.get("onclick") or ""
        if not href and not onclick:
            continue
        nid = extract_notice_id(href, onclick)
        if not nid or nid in seen_on_page:
            continue

        tr = el if el.name == "tr" else el.find_parent("tr")
        link_el = el if el.name == "a" else (tr.find("a") if tr else None)
        table = tr.find_parent("table") if tr else None
        if table is not None and id(table) not in header_cache:
            header_cache[id(table)] = map_table_headers(table)
        hmap = header_cache.get(id(table), {}) if table is not None else {}

        link_title = clean_text_without_badges(link_el) if link_el else ""
        attr_title = collapse_ws(link_el.get("title") or "") if link_el else ""
        list_title = link_title
        if (not list_title or list_title.lower() in BAD_TITLE_WORDS) and attr_title:
            list_title = attr_title
        if list_title.lower() in BAD_TITLE_WORDS:
            list_title = ""

        list_inst = ""
        list_rgn = ""
        list_hire = ""
        list_rec = ""
        list_ncs = ""
        list_reg = ""
        list_end = ""
        list_state = ""

        if tr:
            cells = tr.find_all(["th", "td"], recursive=False)

            def cell(key: str) -> str:
                idx = hmap.get(key)
                if idx is not None and idx < len(cells):
                    return collapse_ws(cells[idx].get_text(" ", strip=True))
                return ""

            list_inst = cell("inst")
            if "title" in hmap and hmap["title"] < len(cells) and not list_title:
                list_title = clean_text_without_badges(cells[hmap["title"]])
            list_rgn = cell("rgn")
            list_hire = cell("hire")
            list_rec = cell("rec")
            list_ncs = cell("ncs")
            list_reg = format_date(cell("reg")) or ""

            end_raw = cell("end")
            if end_raw:
                _, parsed_end = parse_period_or_deadline(end_raw, is_deadline_only=True)
                list_end = parsed_end
            period_raw = cell("period")
            if period_raw:
                p_start, p_end = parse_period_or_deadline(period_raw, is_deadline_only=False)
                if not list_reg and p_start:
                    list_reg = p_start
                if not list_end and p_end:
                    list_end = p_end

            list_state = cell("state")

            if not list_inst:
                inst_el = tr.find(class_=re.compile(r"inst|comp|org|agency", re.I))
                if inst_el:
                    cand = collapse_ws(inst_el.get_text(" ", strip=True))
                    if is_valid_inst(cand):
                        list_inst = cand

            if not list_end:
                tr_text = collapse_ws(tr.get_text(" ", strip=True))
                m_rng = re.search(r"[~～]\s*'?(?:20)?[2-3]\d\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2}", tr_text)
                if m_rng:
                    _, list_end = parse_period_or_deadline(m_rng.group(0), is_deadline_only=True)

            if not list_state:
                for c in cells:
                    txt = collapse_ws(c.get_text(" ", strip=True))
                    if is_closed_state(txt):
                        list_state = txt
                        break
        else:
            li = el.find_parent("li")
            if li:
                inst_el = li.find(class_=re.compile(r"inst|comp|org|agency|name", re.I))
                if inst_el:
                    cand = collapse_ws(inst_el.get_text(" ", strip=True))
                    if is_valid_inst(cand):
                        list_inst = cand
                li_text = collapse_ws(li.get_text(" ", strip=True))
                if is_closed_state(li_text):
                    list_state = "마감"

        seen_on_page.add(nid)
        rows.append({
            "nid": nid,
            "list_title": list_title,
            "list_inst": list_inst,
            "list_rgn": list_rgn,
            "list_hire": list_hire,
            "list_rec": list_rec,
            "list_ncs": list_ncs,
            "list_reg": list_reg,
            "list_end": list_end,
            "list_closed": is_closed_state(list_state),
        })

    if not rows:
        raw_ids = re.findall(
            r"(?:recruitview\.do\?(?:[^\"'\s<>]*&)?idx=|fnDetail\s*\(\s*['\"]?|fn_detail\s*\(\s*['\"]?)(\d{4,10})",
            html,
            re.I,
        )
        for nid in dict.fromkeys(raw_ids):
            rows.append({
                "nid": nid,
                "list_title": "",
                "list_inst": "",
                "list_rgn": "",
                "list_hire": "",
                "list_rec": "",
                "list_ncs": "",
                "list_reg": "",
                "list_end": "",
                "list_closed": False,
            })

    return rows


def extract_detail_meta(soup: BeautifulSoup) -> dict[str, str]:
    meta = {}

    def put(raw_k: str, raw_v: str):
        k = norm_key(raw_k)
        v = collapse_ws(raw_v)
        if k and v and len(k) <= 20 and k not in meta:
            meta[k] = v

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            continue
        pending_k = None
        for c in cells:
            if c.name == "th":
                pending_k = c.get_text(" ", strip=True)
            elif c.name == "td" and pending_k:
                put(pending_k, c.get_text(" ", strip=True))
                pending_k = None

    for dl in soup.find_all("dl"):
        items = dl.find_all(["dt", "dd"], recursive=False)
        pending_k = None
        for el in items:
            if el.name == "dt":
                pending_k = el.get_text(" ", strip=True)
            elif el.name == "dd" and pending_k:
                put(pending_k, el.get_text(" ", strip=True))
                pending_k = None

    for li in soup.find_all("li"):
        label = li.find(["strong", "span", "em"], class_=re.compile(r"tit|label|key|dt", re.I), recursive=False)
        if label:
            k = label.get_text(" ", strip=True)
            full_v = li.get_text(" ", strip=True)
            v = full_v[len(k):].strip(" :：") if full_v.startswith(k) else ""
            if v:
                put(k, v)

    return meta


def pick_meta(meta: dict[str, str], exact_keys: tuple[str, ...]) -> str:
    for k in exact_keys:
        if k in meta and meta[k]:
            return meta[k]
    return ""


def extract_inst_name(soup: BeautifulSoup, meta: dict[str, str], list_inst: str, body_text: str) -> str:
    meta_inst = pick_meta(meta, ("기관명", "채용기관명", "채용기관", "소속기관", "담당기관", "공고기관", "기관", "기업명"))
    if is_valid_inst(meta_inst):
        return meta_inst
    if is_valid_inst(list_inst):
        return list_inst

    selectors = [
        ".topInfo .name", ".topInfo .comp", ".topInfo .inst",
        ".view_top .name", ".view-top .name", ".detail_top .name",
        "[class*='instNm']", "[class*='inst_nm']", "[class*='instName']",
        "[class*='company']", "[class*='orgNm']", "[class*='org_name']",
        ".titleH + p", ".titleBox .name", ".tit_area .name",
    ]
    for sel in selectors:
        for el in soup.select(sel):
            cand = clean_text_without_badges(el)
            if is_valid_inst(cand):
                return cand

    if soup.title and soup.title.string:
        parts = [collapse_ws(p) for p in re.split(r"[|｜\-–]", soup.title.string) if collapse_ws(p)]
        for p in parts:
            if is_valid_inst(p) and "채용" not in p and "공고" not in p and len(p) <= 30:
                return p

    m = re.search(r"(?:기관명|채용기관|소속기관)\s*[:：]\s*([^\n\r|]{2,40})", body_text)
    if m:
        cand = collapse_ws(m.group(1))
        if is_valid_inst(cand):
            return cand
    return ""


def extract_exact_title(soup: BeautifulSoup, meta: dict[str, str], list_title: str, inst: str, nid: str) -> str:
    meta_title = pick_meta(meta, ("공고명", "채용제목", "채용공고명", "모집제목", "제목"))
    if is_valid_title(meta_title, inst):
        return meta_title

    selectors = [
        ".topInfo p.titleH", "p.titleH", ".topInfo h2", ".topInfo h3",
        ".view_title", ".view-title", ".board_view_tit",
        ".detail_tit", ".detail-title", ".recruit_tit",
        ".titleBox h2", ".titleBox h3", ".tit_area h2", ".tit_area h3",
        "#content h3", ".contents h3", "#content h2", ".contents h2",
    ]
    detail_title = ""
    for sel in selectors:
        for el in soup.select(sel):
            cand = clean_text_without_badges(el)
            if is_valid_title(cand, inst):
                detail_title = cand
                break
        if detail_title:
            break

    list_ok = is_valid_title(list_title, inst)
    list_truncated = list_ok and (list_title.endswith("...") or list_title.endswith("…"))

    if detail_title and (not list_ok or list_truncated or (len(detail_title) >= len(list_title) and list_title[:6] in detail_title)):
        return detail_title
    if list_ok:
        return list_title
    if detail_title:
        return detail_title
    return f"잡알리오 공고 {nid}"


def extract_dates_combined(meta: dict[str, str], list_reg: str, list_end: str, body_text: str) -> tuple[str, str]:
    reg_date = ""
    end_date = ""

    dl_raw = pick_meta(meta, ("접수마감일", "마감일", "접수마감", "원서마감", "원서접수마감일", "서류마감일", "공고마감일", "종료일"))
    if dl_raw:
        _, end_date = parse_period_or_deadline(dl_raw, is_deadline_only=True)

    pr_raw = pick_meta(meta, ("접수기간", "원서접수기간", "원서접수", "모집기간", "공고기간", "채용기간", "지원기간", "신청기간", "서류접수기간", "기간"))
    if pr_raw:
        p_start, p_end = parse_period_or_deadline(pr_raw, is_deadline_only=False)
        if not reg_date and p_start:
            reg_date = p_start
        if not end_date and p_end:
            end_date = p_end

    rg_raw = pick_meta(meta, ("등록일", "공고일", "게시일", "작성일", "공고등록일", "접수시작일", "시작일"))
    if rg_raw and not reg_date:
        reg_date = format_date(rg_raw) or ""

    if not reg_date and list_reg:
        reg_date = list_reg
    if not end_date and list_end:
        end_date = list_end

    if not end_date:
        m = re.search(r"(?:접수\s*마감일?|원서\s*마감|서류\s*마감일?|마감\s*일|공고\s*마감)\s*[:：]?\s*([^\n]{0,60})", body_text)
        if m:
            _, e = parse_period_or_deadline(m.group(1), is_deadline_only=True)
            if e:
                end_date = e

    if not end_date or not reg_date:
        for m in re.finditer(r"(?:접수\s*기간|원서\s*접수|모집\s*기간|공고\s*기간|채용\s*기간|지원\s*기간)\s*[:：]?\s*([^\n]{0,90})", body_text):
            s, e = parse_period_or_deadline(m.group(1), is_deadline_only=False)
            if not reg_date and s:
                reg_date = s
            if not end_date and e:
                end_date = e
            if end_date:
                break

    if not end_date:
        head = body_text[:3000]
        m = re.search(
            r"20[2-3]\d\s*(?:년|[./-])\s*\d{1,2}\s*(?:월|[./-])\s*\d{1,2}(?:\s*일)?[^\n~～]{0,20}[~～][^\n]{0,35}",
            head,
        )
        if m:
            s, e = parse_period_or_deadline(m.group(0), is_deadline_only=False)
            if not reg_date and s:
                reg_date = s
            if e:
                end_date = e

    return reg_date, end_date


def extract_attachment_links(soup: BeautifulSoup, detail_url: str) -> list[dict]:
    files = []
    seen_urls = set()
    for a in soup.find_all("a"):
        href = a.get("href") or ""
        onclick = a.get("onclick") or ""
        fname = collapse_ws(a.get_text(" ", strip=True))
        lower_f = fname.lower()

        if any(w in fname for w in SKIP_FILE_WORDS):
            continue

        full_url = ""
        if href and not href.lower().startswith("javascript:"):
            if any(ext in lower_f for ext in (".pdf", ".hwp", ".hwpx")) or any(k in href.lower() for k in ("filedown", "download", "fileno=")):
                full_url = urljoin(detail_url, href)

        combined_js = f"{href} {onclick}"
        if not full_url and combined_js:
            m_no = re.search(r"(?:fileNo|fileDown|fnFileDown|download)\D{0,12}(\d{4,10})", combined_js, re.I)
            if m_no:
                full_url = f"https://www.alio.go.kr/download/download.json?fileNo={m_no.group(1)}"

        if not full_url or full_url in seen_urls:
            continue

        is_zip = lower_f.endswith(".zip") or ".zip" in lower_f
        if is_zip and not any(w in fname for w in KEEP_ZIP_WORDS):
            continue

        seen_urls.add(full_url)
        files.append({"atchFileUrl": full_url, "atchFileNm": fname or "첨부파일", "atchType": "A"})
    return files


def extract_text_from_bytes(file_bytes: bytes, filename: str) -> str:
    if not file_bytes:
        return ""
    lower_name = (filename or "").lower()

    if file_bytes[:4] == b"%PDF" or lower_name.endswith(".pdf"):
        try:
            reader = PdfReader(io.BytesIO(file_bytes))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as e:
            print(f"PDF 파싱 실패 ({filename}): {e}")
            return ""

    if file_bytes[:2] == b"PK" or lower_name.endswith(".hwpx") or lower_name.endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                names = sorted(zf.namelist())
                hwpx_sections = [n for n in names if n.startswith("Contents/section") and n.endswith(".xml")]
                if hwpx_sections:
                    texts = []
                    for name in hwpx_sections:
                        root = ET.fromstring(zf.read(name))
                        texts.append(" ".join(root.itertext()))
                    return "\n".join(texts)

                inner_texts = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    try:
                        inner_name = info.filename.encode("cp437").decode("cp949")
                    except Exception:
                        inner_name = info.filename
                    if any(w in inner_name for w in SKIP_FILE_WORDS):
                        continue
                    if any(inner_name.lower().endswith(ext) for ext in (".pdf", ".hwpx", ".hwp")):
                        inner_bytes = zf.read(info)
                        extracted = extract_text_from_bytes(inner_bytes, inner_name)
                        if extracted:
                            inner_texts.append(f"[압축 내부: {inner_name}]\n{extracted[:10000]}")
                return "\n\n".join(inner_texts)
        except Exception as e:
            print(f"ZIP/HWPX 파싱 실패 ({filename}): {e}")
            return ""

    if file_bytes[:4] == b"\xd0\xcf\x11\xe0" or lower_name.endswith(".hwp"):
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                hwp_path = os.path.join(tmpdir, "input.hwp")
                with open(hwp_path, "wb") as f:
                    f.write(file_bytes)
                subprocess.run(
                    ["libreoffice", "--headless", "--convert-to", "pdf", hwp_path, "--outdir", tmpdir],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                )
                pdf_path = os.path.join(tmpdir, "input.pdf")
                if os.path.exists(pdf_path):
                    reader = PdfReader(pdf_path)
                    return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as e:
            print(f"HWP 변환 건너뜀 ({filename}): {e}")
            return ""
    return ""


def extract_text_from_file(session: requests.Session, file_url: str, filename: str, referer_url: str) -> str:
    if not file_url:
        return ""
    try:
        headers = {**ALIO_WEB_HEADERS, "Referer": referer_url}
        resp = request_with_retry(session, "GET", file_url, headers=headers, timeout=(15, 30), retries=2, label=filename)
        resp.raise_for_status()
        cd = resp.headers.get("Content-Disposition", "")
        if cd:
            m_fn = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd, re.I)
            if m_fn:
                real_name = unquote(m_fn.group(1).strip())
                if any(w in real_name for w in SKIP_FILE_WORDS):
                    return ""
                filename = real_name
        return extract_text_from_bytes(resp.content, filename)
    except Exception as e:
        print(f"첨부파일 다운로드 건너뜀 ({filename}): {e}")
        return ""


def is_region_obviously_excluded(rgn_text: str) -> bool:
    t = collapse_ws(rgn_text)
    if not t:
        return False
    if any(k in t for k in SEOUL_ALLOWED_KEYWORDS):
        return False
    if re.search(r"(^|\s)외(\s|$|\d)", t):
        return False
    return True


def is_career_only_obviously_excluded(rec_text: str, title: str) -> bool:
    r = collapse_ws(rec_text)
    t = collapse_ws(title)
    if not r or "경력" not in r:
        return False
    if any(k in r for k in ("신입", "무관", "인턴", "제한없음", "R2010", "R2030")):
        return False
    if any(k in t for k in ("신입", "공채", "공개채용", "인턴", "무관")):
        return False
    return True


def scrape_job_alio_web(initial_run: bool, today_iso: str, daily_cutoff: str) -> tuple[list, requests.Session, str]:
    print("잡알리오 공식 웹(job.alio.go.kr) 전체 수집 모드로 전환합니다.")
    session = requests.Session()
    session.headers.update(ALIO_WEB_HEADERS)
    dns_status = check_dns("job.alio.go.kr")
    print(f"웹 서버 진단: {dns_status}")

    # 1단계: GET 1회로 쿠키 확보 + 실제 연결 가능 여부 확인 (재시도 포함)
    warmup_resp = None
    diag_parts = []
    try:
        warmup_resp = request_with_retry(
            session,
            "GET",
            f"{JOB_ALIO_WEB}/recruit.do",
            params={"ing": "2", "pageNo": "1"},
            timeout=(25, 40),
            retries=3,
            label="웹 초기 GET",
        )
    except Exception as e:
        diag_parts.append(f"GET 초기연결 예외({type(e).__name__})")

    # 2단계: POST 전체 -> (실패/빈결과 시) 이미 받은 GET 결과 -> POST 서울필터 순으로 확인
    active_mode = None
    active_base = None
    first_page_rows = []

    if warmup_resp is None:
        print("초기 GET 연결 실패 -> 15초 대기 후 POST로 1회 추가 확인합니다.")
        time.sleep(15)
        try:
            resp = request_with_retry(
                session,
                "POST",
                f"{JOB_ALIO_WEB}/recruit.do",
                data={"ing": "2", "pageNo": "1"},
                timeout=(25, 40),
                retries=2,
                label="웹 백업 POST",
            )
            if resp.status_code == 200:
                cand = parse_list_page(fix_encoding(resp))
                if cand:
                    active_mode, active_base, first_page_rows = "post", {"ing": "2"}, cand
        except Exception as e:
            diag_parts.append(f"POST 백업 예외({type(e).__name__})")
    else:
        # POST 전체 우선 시도
        try:
            resp_post = request_with_retry(
                session,
                "POST",
                f"{JOB_ALIO_WEB}/recruit.do",
                data={"ing": "2", "pageNo": "1"},
                timeout=(25, 40),
                retries=2,
                label="웹 1페이지 POST",
            )
            if resp_post.status_code == 200:
                cand = parse_list_page(fix_encoding(resp_post))
                if cand:
                    active_mode, active_base, first_page_rows = "post", {"ing": "2"}, cand
                else:
                    diag_parts.append(f"POST 전체 0건(HTTP {resp_post.status_code})")
        except Exception as e:
            diag_parts.append(f"POST 전체 예외({type(e).__name__})")

        # 이미 받은 warmup GET 응답 재사용
        if not first_page_rows and warmup_resp.status_code == 200:
            cand = parse_list_page(fix_encoding(warmup_resp))
            if cand:
                active_mode, active_base, first_page_rows = "get", {"ing": "2"}, cand
            else:
                diag_parts.append(f"GET 전체 0건(HTTP {warmup_resp.status_code})")

        # 최후 백업: 서울필터 POST
        if not first_page_rows:
            try:
                resp_seoul = request_with_retry(
                    session,
                    "POST",
                    f"{JOB_ALIO_WEB}/recruit.do",
                    data={"ing": "2", "pageNo": "1", "work_rgn_lst": "R3010"},
                    timeout=(25, 40),
                    retries=2,
                    label="웹 서울필터 POST",
                )
                if resp_seoul.status_code == 200:
                    cand = parse_list_page(fix_encoding(resp_seoul))
                    if cand:
                        active_mode, active_base, first_page_rows = "post", {"ing": "2", "work_rgn_lst": "R3010"}, cand
                    else:
                        diag_parts.append(f"POST 서울필터 0건(HTTP {resp_seoul.status_code})")
            except Exception as e:
                diag_parts.append(f"POST 서울필터 예외({type(e).__name__})")

    if not first_page_rows:
        now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
        web_diag = f"{now_str} | {dns_status} | " + " / ".join(diag_parts)
        print(f"잡알리오 웹 목록 1페이지 수신 실패: {web_diag}")
        return [], session, web_diag

    print(f"목록 수집 방식 확정: {active_mode.upper()} {active_base} (1페이지 {len(first_page_rows)}건)")

    seen_ids = set()
    collected_list_rows = []
    max_pages = 150
    consecutive_closed_pages = 0
    web_diag = ""

    for page in range(1, max_pages + 1):
        try:
            if page == 1:
                page_rows = first_page_rows
            else:
                req_kwargs = (
                    {"data": {**active_base, "pageNo": str(page)}}
                    if active_mode == "post"
                    else {"params": {**active_base, "pageNo": str(page)}}
                )
                resp = request_with_retry(
                    session,
                    active_mode.upper(),
                    f"{JOB_ALIO_WEB}/recruit.do",
                    timeout=(25, 40),
                    retries=3,
                    label=f"목록 {page}페이지",
                    **req_kwargs,
                )
                if resp.status_code != 200:
                    print(f"목록 {page}페이지 HTTP {resp.status_code} - 수집 종료")
                    break
                page_rows = parse_list_page(fix_encoding(resp))

            new_rows = [r for r in page_rows if r["nid"] not in seen_ids]
            if not new_rows:
                print(f"목록 수집 종료: {page}페이지에서 추가 신규 ID 없음")
                break

            closed_on_page = 0
            old_on_page = 0
            for r in new_rows:
                seen_ids.add(r["nid"])
                is_exp = r["list_closed"] or (bool(r["list_end"]) and r["list_end"] < today_iso)
                if is_exp:
                    closed_on_page += 1
                    continue
                if not initial_run and r["list_reg"] and r["list_reg"] < daily_cutoff:
                    old_on_page += 1
                collected_list_rows.append(r)

            if page % 10 == 0 or page <= 3:
                print(f"목록 {page}페이지 확인 완료 (누적 진행중 ID: {len(collected_list_rows)}건)")

            if closed_on_page == len(new_rows):
                consecutive_closed_pages += 1
                if consecutive_closed_pages >= 2:
                    break
            else:
                consecutive_closed_pages = 0

            if not initial_run and page >= 3 and (old_on_page + closed_on_page) == len(new_rows):
                break

            time.sleep(0.3)
        except Exception as e:
            web_diag = f"웹 목록 {page}페이지 오류: {type(e).__name__}"
            print(web_diag)
            break

    print(f"목록 단계 확보된 미마감 전체 공고 수: {len(collected_list_rows)}건 (총 탐색 ID: {len(seen_ids)}건)")

    items = []
    skipped_rgn = 0
    skipped_career = 0
    for row in collected_list_rows:
        if is_region_obviously_excluded(row["list_rgn"]):
            skipped_rgn += 1
            continue
        if is_career_only_obviously_excluded(row["list_rec"], row["list_title"]):
            skipped_career += 1
            continue

        nid = row["nid"]
        detail_url = f"{JOB_ALIO_WEB}/recruitview.do?idx={nid}"
        try:
            d_resp = request_with_retry(
                session,
                "GET",
                detail_url,
                headers={**ALIO_WEB_HEADERS, "Referer": f"{JOB_ALIO_WEB}/recruit.do"},
                timeout=(20, 35),
                retries=2,
                label=f"상세 {nid}",
            )
            soup = BeautifulSoup(fix_encoding(d_resp), "html.parser")
            meta = extract_detail_meta(soup)
            files = extract_attachment_links(soup, detail_url)

            body_soup = BeautifulSoup(str(soup), "html.parser")
            for tag in body_soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            body_text = body_soup.get_text(separator="\n", strip=True)[:10000]

            inst = extract_inst_name(soup, meta, row["list_inst"], body_text)
            title = extract_exact_title(soup, meta, row["list_title"], inst, nid)
            reg_date, end_date = extract_dates_combined(meta, row["list_reg"], row["list_end"], body_text)

            rgn = pick_meta(meta, ("근무지", "근무지역", "지역")) or row["list_rgn"]
            rec_se = pick_meta(meta, ("채용구분", "경력구분", "경력")) or row["list_rec"] or "신입"
            hire_type = pick_meta(meta, ("고용형태", "채용형태")) or row["list_hire"]
            ncs = pick_meta(meta, ("채용분야", "NCS분류", "NCS직무", "직무분야")) or row["list_ncs"]
            nope_raw = pick_meta(meta, ("채용인원", "모집인원", "선발인원", "모집수", "인원"))
            m_nope = re.search(r"(\d+)", nope_raw)
            nope = int(m_nope.group(1)) if m_nope else 0

            items.append({
                "recrutPblntSn": nid,
                "recrutPbancTtl": title,
                "instNm": inst,
                "workRgnNmLst": rgn,
                "recrutSeNm": rec_se,
                "hireTypeNmLst": hire_type,
                "ncsCdNmLst": ncs,
                "recrutNope": nope,
                "pbancBgngYmd": reg_date,
                "pbancEndYmd": end_date,
                "srcUrl": detail_url,
                "_web_body": body_text,
                "_web_files": files,
                "_meta_summary": json.dumps(meta, ensure_ascii=False)[:1500],
            })
            time.sleep(0.25)
        except Exception as e:
            print(f"상세 페이지 수집 실패 ({nid}): {e}")
            items.append({
                "recrutPblntSn": nid,
                "recrutPbancTtl": row["list_title"] or f"잡알리오 공고 {nid}",
                "instNm": row["list_inst"],
                "workRgnNmLst": row["list_rgn"],
                "recrutSeNm": row["list_rec"] or "신입",
                "hireTypeNmLst": row["list_hire"],
                "ncsCdNmLst": row["list_ncs"],
                "recrutNope": 0,
                "pbancBgngYmd": row["list_reg"],
                "pbancEndYmd": row["list_end"],
                "srcUrl": detail_url,
                "_web_body": "",
                "_web_files": [],
                "_meta_summary": "",
            })

    print(f"상세 수집 완료: {len(items)}건 (1차 타지역 제외: {skipped_rgn}건, 1차 순수경력 제외: {skipped_career}건)")
    if not items:
        web_diag = f"목록 {len(collected_list_rows)}건 중 상세 통과 0건 (타지역 제외:{skipped_rgn}, 경력 제외:{skipped_career})"
    return items, session, web_diag


# ==========================================
# 6. Gemini 분석 & 노션 업로드
# ==========================================
def parse_gemini_json(raw_text: str) -> dict:
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def analyze_with_gemini(title: str, inst: str, hire_type: str, full_text: str, has_attachment: bool) -> dict:
    att_note = (
        "첨부파일 본문이 정상 추출되어 아래에 포함됨."
        if has_attachment
        else "첨부파일 본문이 추출되지 않았음. 본문에 '붙임 참조'·'공고문 참조'만 적힌 공개채용/일반직 공고라면 '부적합'으로 버리지 말고 '부분적합'으로 판정하라."
    )
    prompt = f"""
너는 공공기관 채용공고 분석 전문가야. 아래 채용공고 내용과 지원자 조건을 대조해 JSON 형식으로만 답해.

[지원자 조건]
{MY_CRITERIA}

[첨부파일 상태]
{att_note}

[공고 기본정보]
- 기관명: {inst or "(미확인 - 본문에서 찾아 기입)"}
- 공고명: {title}
- 고용형태: {hire_type}

[공고 상세 및 첨부파일 본문]
{full_text[:28000]}

[출력 JSON 스키마]
{{
  "judgment": "적합" 또는 "부분적합" 또는 "부적합",
  "reason": "판정 사유 요약 (1~2문장, 청년인턴은 '[청년인턴] ', 대민 상담직은 '[상담/민원] '을 맨 앞에 표기)",
  "summary": "1. 고용형태 및 채용직렬(세부 분야)\\n2. 모집인원 및 근무지\\n3. 지원자격 및 우대사항\\n4. 전형절차 및 주요일정 순서로 깔끔하게 정리한 요약문",
  "inst_name": "본문에서 확인한 정확한 기관명 (모를 경우 빈 문자열)",
  "reg_date": "본문에서 확인한 등록일/접수시작일 YYYY-MM-DD (모를 경우 빈 문자열)",
  "end_date": "본문에서 확인한 접수마감일 YYYY-MM-DD (모를 경우 빈 문자열)"
}}
"""
    total_attempts = 6
    for attempt in range(total_attempts):
        model_name = GEMINI_MODELS[attempt % len(GEMINI_MODELS)]
        try:
            response = gemini_client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            time.sleep(2.5)
            return parse_gemini_json(response.text)
        except Exception as e:
            err_msg = str(e)
            if "404" in err_msg:
                print(f"모델 미지원({model_name}), 다음 모델로 전환합니다.")
                continue
            if any(code in err_msg for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded")):
                wait_sec = min(10 * (attempt + 1), 35)
                print(f"AI 서버 일시 혼잡({model_name}) -> {wait_sec}초 대기 후 재시도 ({attempt + 1}/{total_attempts})...")
                time.sleep(wait_sec)
            else:
                print(f"AI 분석 예외({model_name}): {err_msg[:200]}")
                time.sleep(4)

    return {
        "judgment": "부분적합",
        "reason": "[AI 서버 혼잡 보류] 제미나이 무료 서버 일시 과부하로 자동 판별을 건너뛰어 직접 확인이 필요합니다.",
        "summary": "AI 서버 일시 응답 지연으로 본문 요약을 생성하지 못했습니다. 상단 공고 URL을 눌러 원문을 확인해 주세요.",
        "inst_name": "",
        "reg_date": "",
        "end_date": "",
    }


def upload_to_notion(item: dict, detail: dict, ai_result: dict, final_url: str, inst: str, reg_date: str, end_date: str):
    notice_id = str(item.get("recrutPblntSn") or "")
    judgment = ai_result.get("judgment") or "부분적합"
    if judgment not in ("적합", "부분적합", "부적합"):
        judgment = "부분적합"

    raw_title = collapse_ws(item.get("recrutPbancTtl") or f"잡알리오 공고 {notice_id}")
    display_title = f"[부분적합] {raw_title}" if judgment == "부분적합" else raw_title
    icon_emoji = "✅" if judgment == "적합" else "🔶"

    recrut_se_raw = (item.get("recrutSeNm") or detail.get("recrutSeNm") or "신입").split(",")[0]
    recrut_se = collapse_ws(recrut_se_raw)[:80] or "신입"
    nope_val = item.get("recrutNope") if item.get("recrutNope") is not None else detail.get("recrutNope", 0)
    nope_int = int(nope_val) if str(nope_val).isdigit() else 0

    properties = {
        "공고명": {"title": [{"text": {"content": display_title[:500]}}]},
        "적합판정": {"select": {"name": judgment}},
        "지원상태": {"select": {"name": "검토전"}},
        "기관명": {"rich_text": [{"text": {"content": (inst or "")[:200]}}]},
        "채용구분": {"select": {"name": recrut_se}},
        "고용형태": {"multi_select": to_multi_select(item.get("hireTypeNmLst") or detail.get("hireTypeNmLst"))},
        "근무지": {"multi_select": to_multi_select(item.get("workRgnNmLst") or detail.get("workRgnNmLst"))},
        "NCS 직무": {"multi_select": to_multi_select(item.get("ncsCdNmLst") or detail.get("ncsCdNmLst"))},
        "모집인원": {"number": nope_int},
        "공고 ID": {"rich_text": [{"text": {"content": notice_id}}]},
    }

    if final_url and final_url.startswith("http"):
        properties["공고 URL"] = {"url": final_url}
    if reg_date and is_valid_date_str(reg_date):
        properties["등록일"] = {"date": {"start": reg_date}}
    if end_date and is_valid_date_str(end_date):
        properties["접수마감일"] = {"date": {"start": end_date}}

    create_notion_page({
        "parent": {"database_id": NOTION_DB_ID},
        "properties": properties,
        "children": [
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": [{"type": "text", "text": {"content": f"[{judgment}] {ai_result.get('reason', '')}"[:1900]}}],
                    "icon": {"emoji": icon_emoji},
                },
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": ai_result.get("summary", "")[:1900]}}]
                },
            },
        ],
    })
    time.sleep(0.4)


def upload_notice_alert_to_notion(checked_count: int, raw_total: int, diag_msg: str):
    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    today_label = now_kst.strftime("%m/%d")

    if raw_total == 0:
        title = f"⚠️ [{today_label}] 잡알리오 데이터 수신 실패 (점검 필요)"
        detail_msg = f"잡알리오 서버에서 데이터를 받아오지 못했습니다. (상세: {diag_msg[:500]})"
        emoji = "⚠️"
    else:
        title = f"📭 [{today_label}] 조건에 맞는 신규 공고 없음"
        detail_msg = f"{today_iso} 자동 점검 완료: 새로 확인된 공고 {checked_count}건 중 지원 조건에 맞는 공고가 없었습니다."
        emoji = "🔔"

    create_notion_page({
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "공고명": {"title": [{"text": {"content": title}}]},
            "적합판정": {"select": {"name": "알림"}},
            "지원상태": {"select": {"name": "패스"}},
            "기관명": {"rich_text": [{"text": {"content": "자동화 시스템 알림"}}]},
            "등록일": {"date": {"start": today_iso}},
        },
        "children": [
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": [{"type": "text", "text": {"content": detail_msg}}],
                    "icon": {"emoji": emoji},
                },
            }
        ],
    })


# ==========================================
# 7. 메인 실행 로직
# ==========================================
def main():
    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    daily_cutoff = (now_kst - timedelta(days=3)).strftime("%Y-%m-%d")

    existing_ids = preload_existing_ids()
    initial_run = len(existing_ids) == 0
    if initial_run:
        print("초기 실행 감지: 마감되지 않은 잡알리오 전체 진행 중 공고를 수집합니다.")
    else:
        print(f"일일 실행 모드 (기존 DB 공고 {len(existing_ids)}건): 최근 3일 이내 신규 공고를 확인합니다.")

    all_items = []
    api_diag = ""
    web_diag = ""
    page_items, diag = call_alio_post(ALIO_LIST_URL, {"pageNo": 1, "numOfRows": 100, "ongoingYn": "Y"})
    api_diag = diag
    if page_items:
        all_items.extend(page_items)
        for page in range(2, 50 if initial_run else 5):
            more, _ = call_alio_post(ALIO_LIST_URL, {"pageNo": page, "numOfRows": 100, "ongoingYn": "Y"})
            if not more:
                break
            all_items.extend(more)
            if len(more) < 100:
                break
        session = requests.Session()
        session.headers.update(ALIO_WEB_HEADERS)
        print(f"오픈 API 조회 건수: {len(all_items)}건")
    else:
        print(f"오픈 API 미응답({api_diag}) -> 잡알리오 공식 웹 수집으로 전환합니다.")
        all_items, session, web_diag = scrape_job_alio_web(initial_run, today_iso, daily_cutoff)

    checked_count = 0
    uploaded_count = 0
    stats = {"closed": 0, "region": 0, "career": 0, "dup": 0, "old": 0, "rejected": 0}

    for idx, item in enumerate(all_items, start=1):
        notice_id = str(item.get("recrutPblntSn") or "").strip()
        title = collapse_ws(item.get("recrutPbancTtl") or "")
        inst = collapse_ws(item.get("instNm") or "")
        reg_date = format_date(item.get("pbancBgngYmd")) or ""
        end_date = format_date(item.get("pbancEndYmd")) or ""
        ongoing_yn = str(item.get("ongoingYn") or "").upper()

        if ongoing_yn == "N" or (end_date and end_date < today_iso):
            stats["closed"] += 1
            continue

        rgn_check = f"{item.get('workRgnLst') or ''} {item.get('workRgnNmLst') or ''}".strip()
        if is_region_obviously_excluded(rgn_check):
            stats["region"] += 1
            continue

        rec_check = f"{item.get('recrutSe') or ''} {item.get('recrutSeNm') or ''}".strip()
        if is_career_only_obviously_excluded(rec_check, title):
            stats["career"] += 1
            continue

        if not initial_run and reg_date and reg_date < daily_cutoff:
            stats["old"] += 1
            continue

        if not notice_id or notice_id in existing_ids:
            stats["dup"] += 1
            continue

        checked_count += 1
        existing_ids.add(notice_id)

        detail = {}
        if "_web_body" in item:
            detail["files"] = item.get("_web_files", [])
        else:
            try:
                d_items, _ = call_alio_post(ALIO_DETAIL_URL, {"recrutPblntSn": notice_id})
                detail = d_items[0] if d_items else {}
            except Exception as e:
                print(f"상세 조회 실패 ({notice_id}): {e}")

        hire_type = item.get("hireTypeNmLst") or detail.get("hireTypeNmLst") or ""
        raw_src = str(detail.get("srcUrl") or item.get("srcUrl") or "").strip()
        if raw_src.startswith("/"):
            raw_src = f"{BASE_DOMAIN}{raw_src}"
        final_url = raw_src if raw_src.startswith("http") else f"{JOB_ALIO_WEB}/recruitview.do?idx={notice_id}"

        texts = [
            f"[메타정보] {item.get('_meta_summary', '')}",
            item.get("_web_body", ""),
            f"채용직무(NCS): {detail.get('ncsCdNmLst') or item.get('ncsCdNmLst') or ''}",
            f"학력조건: {detail.get('acbgCondNmLst') or item.get('acbgCondNmLst') or ''}",
            f"지원자격: {detail.get('aplyQlfcCn') or item.get('aplyQlfcCn') or ''}",
            f"우대내용: {detail.get('prefCn') or item.get('prefCn') or ''}",
            f"우대조건: {detail.get('prefCondCn') or item.get('prefCondCn') or ''}",
            f"전형절차: {detail.get('scrnprcdrMthdExpln') or item.get('scrnprcdrMthdExpln') or ''}",
        ]

        extracted_att_len = 0
        for f in (detail.get("files") or []):
            if isinstance(f, dict):
                f_url = f.get("atchFileUrl") or f.get("fileUrl") or f.get("url") or ""
                f_name = f.get("atchFileNm") or f.get("fileNm") or f.get("name") or ""
                f_type = f.get("atchType") or ""
                if f_type in ("", "A", "C", "Z") and f_url:
                    extracted = extract_text_from_file(session, f_url, f_name, final_url)
                    if extracted:
                        extracted_att_len += len(extracted.strip())
                        texts.append(f"[첨부파일: {f_name}]\n{extracted[:12000]}")

        combined_text = "\n\n".join(t for t in texts if t and t.strip())
        ai_result = analyze_with_gemini(title, inst, hire_type, combined_text, extracted_att_len >= 100)

        if not inst and is_valid_inst(ai_result.get("inst_name", "")):
            inst = collapse_ws(ai_result["inst_name"])
        if not reg_date and ai_result.get("reg_date"):
            reg_date = format_date(ai_result["reg_date"]) or ""
        if not end_date and ai_result.get("end_date"):
            end_date = format_date(ai_result["end_date"]) or ""

        if end_date and end_date < today_iso:
            stats["closed"] += 1
            print(f"[{idx}/{len(all_items)}] 마감 제외 | {inst} | {title} | 마감: {end_date}")
            continue

        judgment = ai_result.get("judgment") or "부분적합"
        print(f"[{idx}/{len(all_items)}] [{inst or '기관미확인'}] {title} | 마감: {end_date or '미확인'} | 판정: {judgment}")

        if judgment in ("적합", "부분적합"):
            upload_to_notion(item, detail, ai_result, final_url, inst, reg_date, end_date)
            uploaded_count += 1
        else:
            stats["rejected"] += 1

    print(
        f"완료 요약 -> AI 검토: {checked_count}건 / 노션 업로드: {uploaded_count}건 | "
        f"제외(마감:{stats['closed']}, 타지역:{stats['region']}, 경력전용:{stats['career']}, "
        f"이전등록:{stats['old']}, 중복:{stats['dup']}, 부적합:{stats['rejected']})"
    )
    if uploaded_count == 0:
        final_diag = f"API: {api_diag} / 웹: {web_diag}" if web_diag else api_diag
        upload_notice_alert_to_notion(checked_count, len(all_items), final_diag)


if __name__ == "__main__":
    main()
