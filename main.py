import os
import io
import re
import time
import json
import zipfile
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from urllib.parse import unquote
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

# 2차 AI(Gemini) 정밀 판별 조건 (행정·사무·경영·조사·통계·데이터 직렬 포함)
MY_CRITERIA = """
공고의 상세 내용과 첨부파일을 읽고 아래 기준에 따라 '적합', '부분적합', '부적합' 중 하나로 판정하라.

[공통 절대 제외 조건 - 아래에 해당하면 무조건 '부적합']
1. 근무지에 '서울'이 없는 공고
2. 신입 지원이 불가능하고 경력직만 뽑는 공고
3. 아래 허용 직렬이 단 하나도 없고, 순수 이공계/의료/현장 특수직만 채용하는 공고
   - 제외 특수직: 보건직, 간호직, 의료직, 약무직, 토목·건축·전기·기계·화공·환경 등 엔지니어링 기술직, 전문 소프트웨어 개발/보안 전산직, 석·박사 학위 필수 전문연구직, 시설관리·미화·경비·운전·조리 등 기능직
4. 전체 모집 인원이 장애인, 보훈/국가유공자, 저소득층, 자립준비청년 등 '사회형평성(제한경쟁) 채용'으로만 구성된 공고
5. 전체 모집 인원이 '고졸(고교졸업자)' 제한 채용으로만 구성된 공고

[1순위: '적합' 판정 기준]
- 위의 제외 조건에 해당하지 않으면서, 일반 대졸(또는 학력무관) 신입이 지원 가능한 아래 직렬이 하나라도 포함된 일반모집 공고:
  ① 행정·사무 계열: 일반행정, 사무직, 사무행정, 경영지원, 경영직, 기획/관리, 인사·총무·재무·회계, 사업관리·사업운영, 교육·홍보 등 문과/상경계 공통 직렬
  ② 통계·조사·데이터 계열: 조사직, 통계직, 데이터분석·데이터기획 (단, 전산개발자 자격증이나 공학 전공이 필수인 개발 직군은 제외)
- 기술직·보건직·고졸전형 등이 함께 올라온 통합 공고라도, 위 ① 또는 ②에 해당하는 일반모집 분야가 포함되어 있으면 '적합'으로 판정.

[2순위: '부분적합' 판정 기준]
- 서울 근무 + 신입 지원 가능 + 일반모집 + 위 ①·② 직렬 포함 조건은 충족했으나,
  세부 조건이 다소 특수한 경우 (예: 상경계/통계학 등 특정 전공 학점·학위가 필수 요건으로 걸려 있거나, 단기 계약직/위촉직/체험형 인턴 등 고용 형태가 정규직과 다른 경우, 또는 공고 본문 일부 확인이 필요한 경우).

[표기 및 우대사항 규칙]
- 청년인턴(체험형/채용형) 공고인 경우 reason 맨 앞에 반드시 '[청년인턴] '을 붙일 것.
- '부분적합'인 경우 어떤 세부 조건 때문에 1순위가 아닌지 reason에 명확히 적을 것.
- 우대사항에 '사회조사분석사 2급' 또는 'ADsP' 자격증이나 통계·데이터 분석 역량 우대 내용이 있으면 summary에 강조할 것.
"""

# ==========================================
# 2. 초기화 및 노션 / API / 웹 수집 도우미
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
}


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


def xml_to_dict_list(xml_text: str) -> list:
    items = []
    try:
        root = ET.fromstring(xml_text)
        for node in root.iter():
            tag = node.tag.split("}")[-1]
            if tag in ("item", "result", "row", "data") and len(list(node)) > 2:
                row = {}
                for child in node:
                    c_tag = child.tag.split("}")[-1]
                    row[c_tag] = (child.text or "").strip()
                if any(k in row for k in ("recrutPblntSn", "recrutPbancTtl", "instNm")):
                    items.append(row)
    except Exception:
        pass
    return items


def find_item_list(obj) -> list:
    if isinstance(obj, list):
        if obj and isinstance(obj[0], dict):
            return obj
        return []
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
    """잡알리오 POST API 호출 (서버 타임아웃 시 즉시 백업 모드로 전환)"""
    last_log = ""
    keys_to_try = [DECODED_ALIO_KEY] if DECODED_ALIO_KEY == RAW_ALIO_KEY else [DECODED_ALIO_KEY, RAW_ALIO_KEY]

    for key_val in keys_to_try:
        payload = {**base_payload, "serviceKey": key_val, "type": "json", "resultType": "json"}
        headers_base = {
            "Accept": "application/json, application/xml, text/xml, */*",
            "User-Agent": "Mozilla/5.0",
            "serviceKey": key_val,
        }
        attempts = [
            ("params", lambda: requests.post(url, params=payload, headers=headers_base, timeout=10)),
            ("form", lambda: requests.post(url, data=payload, headers=headers_base, timeout=10)),
            ("json", lambda: requests.post(url, json=payload, headers=headers_base, timeout=10)),
        ]
        for mode, req_fn in attempts:
            try:
                resp = req_fn()
                text = resp.text.strip()
                if resp.status_code != 200:
                    last_log = f"[{mode}] HTTP {resp.status_code}"
                    continue
                if text.startswith("<"):
                    xml_items = xml_to_dict_list(text)
                    if xml_items:
                        return xml_items, "OK(XML)"
                    last_log = f"[{mode}] XML 응답: {text[:200]}"
                    continue
                data = resp.json()
                if str(data.get("resultCode")) == "5" or "TIMEOUT" in str(data.get("resultMsgEng", "")):
                    return [], "API 서버 타임아웃(웹 수집 전환)"
                items = find_item_list(data)
                if items:
                    return items, "OK(JSON)"
                last_log = f"[{mode}] 빈 결과: {json.dumps(data, ensure_ascii=False)[:200]}"
            except Exception as e:
                last_log = f"[{mode}] 예외: {e}"

    return [], last_log


def scrape_job_alio_web(max_pages: int = 12) -> list:
    """잡알리오 공식 웹(job.alio.go.kr)에서 진행중 서울+신입 공고 직접 수집"""
    print("잡알리오 공식 웹(job.alio.go.kr) 직접 수집 모드로 전환합니다.")
    session = requests.Session()
    session.headers.update(ALIO_WEB_HEADERS)

    seen_ids = set()
    collected = []

    for page in range(1, max_pages + 1):
        try:
            form_data = {
                "pageNo": str(page),
                "ing": "2",
                "work_rgn_lst": "R3010",
                "recrut_se": "R2010,R2030",
            }
            resp = session.post(f"{JOB_ALIO_WEB}/recruit.do", data=form_data, timeout=20)
            if resp.status_code != 200:
                resp = session.get(f"{JOB_ALIO_WEB}/recruit.do", params=form_data, timeout=20)

            page_ids = re.findall(r"(?:recruitview\.do\?idx=|fnDetail\(['\"]?)(\d{5,8})", resp.text)
            new_ids = [nid for nid in dict.fromkeys(page_ids) if nid not in seen_ids]
            if not new_ids:
                break

            for nid in new_ids:
                seen_ids.add(nid)
                detail_url = f"{JOB_ALIO_WEB}/recruitview.do?idx={nid}"
                d_resp = session.get(detail_url, timeout=20)
                soup = BeautifulSoup(d_resp.text, "html.parser")

                meta = {}
                for tr in soup.find_all("tr"):
                    ths = tr.find_all("th")
                    tds = tr.find_all("td")
                    for th, td in zip(ths, tds):
                        k = th.get_text(strip=True)
                        v = td.get_text(" ", strip=True)
                        meta[k] = v

                title_el = soup.find(["h3", "h4", "strong"], class_=re.compile(r"tit|subject", re.I))
                title = title_el.get_text(strip=True) if title_el else (meta.get("채용제목") or meta.get("공고명") or f"잡알리오 공고 {nid}")
                inst = meta.get("기관명") or ""
                rgn = meta.get("근무지") or meta.get("근무지역") or ""
                rec_se = meta.get("채용구분") or meta.get("경력구분") or "신입"
                hire_type = meta.get("고용형태") or ""
                ncs = meta.get("채용분야") or meta.get("NCS분류") or ""
                period = meta.get("접수기간") or meta.get("공고기간") or ""
                dates = re.findall(r"20\d{2}[.-]\d{2}[.-]\d{2}", period)

                # 공고문/직무기술서 핵심 첨부파일만 선별 (지원서·목록표·서식·zip 제외)
                files = []
                skip_words = ("응시원서", "입사지원서", "제출서류", "반환청구서", "개인정보", "동의서", "서약서", "목록표", "양식", "서식")
                for a in soup.find_all("a", href=True):
                    href = a["href"]
                    fname = a.get_text(strip=True)
                    lower_f = fname.lower()
                    if any(w in fname for w in skip_words) or lower_f.endswith(".zip"):
                        continue
                    if any(ext in lower_f for ext in (".pdf", ".hwp", ".hwpx")) or "fileDown" in href or "download" in href.lower():
                        full_f_url = href if href.startswith("http") else f"{JOB_ALIO_WEB}{href if href.startswith('/') else '/' + href}"
                        files.append({"atchFileUrl": full_f_url, "atchFileNm": fname, "atchType": "A"})

                for tag in soup(["script", "style", "nav", "footer", "header"]):
                    tag.decompose()
                body_text = soup.get_text(separator="\n", strip=True)[:8000]

                collected.append({
                    "recrutPblntSn": nid,
                    "recrutPbancTtl": title,
                    "instNm": inst,
                    "workRgnNmLst": rgn or "서울",
                    "recrutSeNm": rec_se,
                    "hireTypeNmLst": hire_type,
                    "ncsCdNmLst": ncs,
                    "pbancBgngYmd": dates[0] if len(dates) >= 1 else "",
                    "pbancEndYmd": dates[-1] if len(dates) >= 2 else (dates[0] if dates else ""),
                    "srcUrl": detail_url,
                    "_web_body": body_text,
                    "_web_files": files,
                })
        except Exception as e:
            print(f"웹 수집 {page}페이지 오류: {e}")
            break

    print(f"잡알리오 웹에서 수집된 공고 수: {len(collected)}건")
    return collected


def normalize_url(url: str) -> str:
    if not url:
        return ""
    url = str(url).strip()
    if url.startswith("/"):
        return f"{BASE_DOMAIN}{url}"
    return url


def format_date(raw_date: str):
    if not raw_date:
        return None
    digits = "".join(ch for ch in str(raw_date) if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return None


def to_multi_select(raw_str: str) -> list:
    if not raw_str:
        return []
    parts = re.split(r"[,/]", str(raw_str))
    return [{"name": part.strip()[:90]} for part in parts if part.strip()]


def is_database_empty() -> bool:
    """노션 DB에 실제 공고('공고 ID'가 있는 행)가 1건도 없는지 확인"""
    res = query_notion_db({
        "filter": {"property": "공고 ID", "rich_text": {"is_not_empty": True}},
        "page_size": 1,
    })
    return len(res.get("results", [])) == 0


def is_already_in_notion(notice_id: str) -> bool:
    res = query_notion_db({
        "filter": {"property": "공고 ID", "rich_text": {"equals": str(notice_id)}}
    })
    return len(res.get("results", [])) > 0


def extract_text_from_file(file_url: str, filename: str) -> str:
    file_url = normalize_url(file_url)
    if not file_url:
        return ""
    try:
        resp = requests.get(file_url, headers=ALIO_WEB_HEADERS, timeout=25)
        resp.raise_for_status()
        file_bytes = resp.content
        lower_name = filename.lower()

        if lower_name.endswith(".pdf"):
            reader = PdfReader(io.BytesIO(file_bytes))
            return "\n".join(page.extract_text() or "" for page in reader.pages)

        if lower_name.endswith(".hwpx"):
            texts = []
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
                for name in sorted(zf.namelist()):
                    if name.startswith("Contents/section") and name.endswith(".xml"):
                        root = ET.fromstring(zf.read(name))
                        texts.append(" ".join(root.itertext()))
            return "\n".join(texts)

        if lower_name.endswith(".hwp"):
            with tempfile.TemporaryDirectory() as tmpdir:
                hwp_path = os.path.join(tmpdir, "input.hwp")
                with open(hwp_path, "wb") as f:
                    f.write(file_bytes)
                subprocess.run(
                    ["libreoffice", "--headless", "--convert-to", "pdf", hwp_path, "--outdir", tmpdir],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                pdf_path = os.path.join(tmpdir, "input.pdf")
                if os.path.exists(pdf_path):
                    reader = PdfReader(pdf_path)
                    return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as e:
        print(f"첨부파일 파싱 건너뜀 ({filename}): {e}")
    return ""


def extract_text_from_url(url: str) -> str:
    url = normalize_url(url)
    if not url or not url.startswith("http"):
        return ""
    try:
        resp = requests.get(url, timeout=15, headers=ALIO_WEB_HEADERS)
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        return soup.get_text(separator="\n", strip=True)[:6000]
    except Exception:
        return ""


def analyze_with_gemini(title: str, inst: str, hire_type: str, full_text: str) -> dict:
    """503/429 서버 혼잡 시 대기 후 다른 무료 Gemini 모델로 자동 우회"""
    prompt = f"""
너는 공공기관 채용공고 분석 전문가야. 아래 채용공고 내용과 지원자 조건을 대조해 JSON 형식으로만 답해.

[지원자 조건]
{MY_CRITERIA}

[공고 기본정보]
- 기관명: {inst}
- 공고명: {title}
- 고용형태: {hire_type}

[공고 상세 및 첨부파일 본문]
{full_text[:25000]}

[출력 JSON 스키마]
{{
  "judgment": "적합" 또는 "부분적합" 또는 "부적합",
  "reason": "판정 사유 요약 (1~2문장, 청년인턴일 경우 맨 앞에 '[청년인턴] ' 표기)",
  "summary": "1. 고용형태 및 채용직렬(세부 분야)\\n2. 모집인원 및 근무지\\n3. 지원자격 및 우대사항\\n4. 전형절차 및 주요일정 순서로 깔끔하게 정리한 요약문"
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
            time.sleep(3.5)  # 무료 티어 분당 호출 제한 보호
            return json.loads(response.text)
        except Exception as e:
            err_msg = str(e)
            if "404" in err_msg:
                print(f"모델 미지원({model_name}), 다음 모델로 전환합니다.")
                continue
            if any(code in err_msg for code in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded")):
                wait_sec = min(10 * (attempt + 1), 35)
                print(f"AI 서버 일시 혼잡({model_name}) -> {wait_sec}초 대기 후 다른 모델로 재시도 ({attempt + 1}/{total_attempts})...")
                time.sleep(wait_sec)
            else:
                print(f"AI 분석 예외 발생({model_name}): {err_msg[:200]}")
                time.sleep(5)

    # 모든 재시도 후에도 서버 혼잡 시 전체 중단 대신 보류 처리
    return {
        "judgment": "부분적합",
        "reason": "[AI 서버 혼잡 보류] 제미나이 무료 서버 일시 과부하(503)로 자동 판별을 건너뛰어 직접 확인이 필요합니다.",
        "summary": "AI 서버 일시 응답 지연으로 본문 요약을 생성하지 못했습니다. 상단 공고 URL을 눌러 원문을 확인해 주세요.",
    }


def upload_to_notion(item: dict, detail: dict, ai_result: dict, final_url: str):
    notice_id = str(item.get("recrutPblntSn") or "")
    judgment = ai_result.get("judgment") or "부분적합"
    if judgment not in ("적합", "부분적합", "부적합"):
        judgment = "부분적합"

    raw_title = item.get("recrutPbancTtl") or "제목 없음"
    display_title = f"[부분적합] {raw_title}" if judgment == "부분적합" else raw_title
    icon_emoji = "✅" if judgment == "적합" else "🔶"

    recrut_se = (item.get("recrutSeNm") or detail.get("recrutSeNm") or "신입").split(",")[0].strip()
    nope = item.get("recrutNope") if item.get("recrutNope") is not None else detail.get("recrutNope", 0)

    properties = {
        "공고명": {"title": [{"text": {"content": display_title[:200]}}]},
        "적합판정": {"select": {"name": judgment}},
        "지원상태": {"select": {"name": "검토전"}},
        "기관명": {"rich_text": [{"text": {"content": (item.get("instNm") or "")[:200]}}]},
        "채용구분": {"select": {"name": recrut_se[:90]}},
        "고용형태": {"multi_select": to_multi_select(item.get("hireTypeNmLst") or detail.get("hireTypeNmLst"))},
        "근무지": {"multi_select": to_multi_select(item.get("workRgnNmLst") or detail.get("workRgnNmLst"))},
        "NCS 직무": {"multi_select": to_multi_select(item.get("ncsCdNmLst") or detail.get("ncsCdNmLst"))},
        "모집인원": {"number": int(nope) if str(nope).isdigit() else 0},
        "공고 URL": {"url": final_url},
        "공고 ID": {"rich_text": [{"text": {"content": notice_id}}]},
    }

    reg_date = format_date(item.get("pbancBgngYmd") or detail.get("pbancBgngYmd"))
    end_date = format_date(item.get("pbancEndYmd") or detail.get("pbancEndYmd"))
    if reg_date:
        properties["등록일"] = {"date": {"start": reg_date}}
    if end_date:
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


def upload_notice_alert_to_notion(checked_count: int, raw_total: int, api_diag: str):
    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    today_label = now_kst.strftime("%m/%d")

    if raw_total == 0:
        title = f"⚠️ [{today_label}] 잡알리오 데이터 수신 실패 (점검 필요)"
        detail_msg = f"잡알리오 서버에서 데이터를 받아오지 못했습니다. (상세: {api_diag[:300]})"
        emoji = "⚠️"
    else:
        title = f"📭 [{today_label}] 조건에 맞는 신규 공고 없음"
        detail_msg = f"{today_iso} 자동 점검 완료: 새로 확인된 서울+신입 공고 {checked_count}건 중 지원 조건에 맞는 공고가 없었습니다."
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
# 3. 메인 실행 로직
# ==========================================
def main():
    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    daily_cutoff = (now_kst - timedelta(days=3)).strftime("%Y-%m-%d")
    initial_cutoff = (now_kst - timedelta(days=90)).strftime("%Y-%m-%d")

    initial_run = is_database_empty()
    if initial_run:
        print("초기 실행 감지: 마감되지 않은 전체 진행 중 공고를 수집합니다.")
        max_pages = 12
    else:
        print("일일 실행 모드: 최근 3일 이내 등록된 신규 공고를 확인합니다.")
        max_pages = 3

    # 1차: 오픈 API로 목록 조회
    all_items = []
    api_diag = ""
    for page in range(1, max_pages + 1):
        payload = {
            "pageNo": page,
            "numOfRows": 100,
            "ongoingYn": "Y",
            "pbancBgngYmd": initial_cutoff.replace("-", "") if initial_run else daily_cutoff.replace("-", ""),
            "pbancEndYmd": today_iso.replace("-", ""),
        }
        page_items, diag = call_alio_post(ALIO_LIST_URL, payload)
        api_diag = diag
        if not page_items:
            break
        all_items.extend(page_items)
        if len(page_items) < 100:
            break

    print(f"오픈 API 조회 건수: {len(all_items)}건 ({api_diag})")

    # 2차: 오픈 API가 0건일 경우 잡알리오 공식 웹에서 직접 수집
    if not all_items:
        all_items = scrape_job_alio_web(max_pages=12 if initial_run else 2)

    checked_count = 0
    uploaded_count = 0

    for idx, item in enumerate(all_items, start=1):
        notice_id = str(item.get("recrutPblntSn") or "")
        title = item.get("recrutPbancTtl") or ""
        inst = item.get("instNm") or ""
        reg_date = format_date(item.get("pbancBgngYmd"))
        end_date = format_date(item.get("pbancEndYmd"))
        ongoing_yn = str(item.get("ongoingYn") or "").upper()

        # 1) 마감된 공고 제외
        if ongoing_yn == "N":
            continue
        if end_date and end_date < today_iso:
            continue

        # 2) 서울 근무 필터
        rgn_code = str(item.get("workRgnLst") or "")
        rgn_name = str(item.get("workRgnNmLst") or "")
        if "R3010" not in rgn_code and "서울" not in rgn_name:
            continue

        # 3) 신입 또는 신입+경력 필터
        rec_code = str(item.get("recrutSe") or "")
        rec_name = str(item.get("recrutSeNm") or "")
        if not any(k in rec_code for k in ("R2010", "R2030")) and "신입" not in rec_name and "무관" not in rec_name:
            continue

        # 4) 일일 실행일 경우 최근 3일 이내 공고만 확인 (초기 실행 시엔 전체 확인)
        if not initial_run and reg_date and reg_date < daily_cutoff:
            continue

        # 5) 이미 노션에 올라간 공고 중복 제외
        if not notice_id or is_already_in_notion(notice_id):
            continue

        checked_count += 1

        detail = {}
        if "_web_body" in item:
            detail["files"] = item.get("_web_files", [])
        else:
            try:
                detail_items, _ = call_alio_post(ALIO_DETAIL_URL, {"recrutPblntSn": notice_id})
                detail = detail_items[0] if detail_items else {}
            except Exception as e:
                print(f"상세 조회 실패 ({notice_id}): {e}")

        hire_type = item.get("hireTypeNmLst") or detail.get("hireTypeNmLst") or ""
        src_url = normalize_url(detail.get("srcUrl") or item.get("srcUrl") or "")
        final_url = src_url if src_url.startswith("http") else f"{JOB_ALIO_WEB}/recruitview.do?idx={notice_id}"

        texts = [
            item.get("_web_body", ""),
            f"채용직무(NCS): {detail.get('ncsCdNmLst') or item.get('ncsCdNmLst') or ''}",
            f"학력조건: {detail.get('acbgCondNmLst') or item.get('acbgCondNmLst') or ''}",
            f"지원자격: {detail.get('aplyQlfcCn') or item.get('aplyQlfcCn') or ''}",
            f"우대내용: {detail.get('prefCn') or item.get('prefCn') or ''}",
            f"우대조건: {detail.get('prefCondCn') or item.get('prefCondCn') or ''}",
            f"전형절차: {detail.get('scrnprcdrMthdExpln') or item.get('scrnprcdrMthdExpln') or ''}",
        ]
        if "_web_body" not in item:
            texts.append(extract_text_from_url(src_url))

        for f in (detail.get("files") or []):
            if isinstance(f, dict):
                f_url = f.get("atchFileUrl") or f.get("fileUrl") or f.get("url") or ""
                f_name = f.get("atchFileNm") or f.get("fileNm") or f.get("name") or ""
                f_type = f.get("atchType") or ""
                if f_type in ("", "A", "C", "Z") and f_url:
                    extracted = extract_text_from_file(f_url, f_name)
                    if extracted:
                        texts.append(f"[첨부파일: {f_name}]\n{extracted}")

        combined_text = "\n\n".join(t for t in texts if t and t.strip())
        ai_result = analyze_with_gemini(title, inst, hire_type, combined_text)
        judgment = ai_result.get("judgment") or "부분적합"
        print(f"[{idx}/{len(all_items)}] [{inst}] {title} -> 판정: {judgment}")

        if judgment in ("적합", "부분적합"):
            upload_to_notion(item, detail, ai_result, final_url)
            uploaded_count += 1

    print(f"서울+신입+미마감 검토 대상: {checked_count}건 / 최종 업로드: {uploaded_count}건")
    if uploaded_count == 0:
        upload_notice_alert_to_notion(checked_count, len(all_items), api_diag)


if __name__ == "__main__":
    main()
