import os
import io
import time
import json
import zipfile
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from google import genai
from google.genai import types

# ==========================================
# 1. 사용자 설정 영역
# ==========================================
ALIO_KEY = os.environ["ALIO_API_KEY"].strip()
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()
NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip()
NOTION_DB_ID = os.environ["NOTION_DB_ID"].strip()

BASE_DOMAIN = "https://opendata.alio.go.kr"
ALIO_LIST_URL = f"{BASE_DOMAIN}/new/v1/recruit/list.do"
ALIO_DETAIL_URL = f"{BASE_DOMAIN}/new/v1/recruit/detail.do"

# 1차 API 필터: 서울 근무 + 신입 / 신입+경력 (고용형태 무관)
BASE_SEARCH_PARAMS = {
    "serviceKey": ALIO_KEY,
    "type": "json",
    "numOfRows": 100,
    "workRgnLst": "R3010",         # 서울 근무
    "recrutSe": "R2010,R2030",     # 신입, 신입+경력
}

# 2차 AI(Gemini) 정밀 판별 조건 (적합 / 부분적합 / 부적합 3단계 분류)
MY_CRITERIA = """
공고의 상세 내용과 첨부파일을 읽고 아래 기준에 따라 '적합', '부분적합', '부적합' 중 하나로 판정하라.

[공통 절대 제외 조건 - 아래에 해당하면 무조건 '부적합']
1. 근무지에 '서울'이 없는 공고
2. 신입 지원이 불가능하고 경력직만 뽑는 공고
3. 행정직(일반행정, 사무행정, 경영지원, 기획/관리 등) 없이 보건직, 간호직, 의료직, 연구직, 기술직, 전산직, 시설/기능직 등 특수직만 채용하는 공고
4. 전체 모집 인원이 장애인, 보훈/국가유공자, 저소득층, 자립준비청년 등 '사회형평성(제한경쟁) 채용'으로만 구성된 공고
5. 전체 모집 인원이 '고졸(고교졸업자)' 제한 채용으로만 구성된 공고

[1순위: '적합' 판정 기준]
- 위의 제외 조건에 해당하지 않으면서, 일반 대졸(또는 학력무관) 신입이 지원 가능한 일반모집 행정직 채용 공고.
- 여러 직렬(기술직, 보건직, 고졸전형 등)이 섞여 있는 통합 공고라도, 내가 지원 가능한 '일반모집 행정직' 분야가 포함되어 있으면 '적합'으로 판정.

[2순위: '부분적합' 판정 기준]
- 위 [공통 절대 제외 조건] 5가지는 모두 피했으나(즉, 서울 근무 + 신입 지원 가능 + 일반모집 + 행정직 포함은 충족),
  세부 자격요건이나 전형 형태가 다소 특수한 경우 (예: 특정 전공/학위/자격증이 필수 요건으로 걸려 있거나, 단기 계약직/위촉직/체험형 인턴 등 고용 조건이 일반적인 정규 신입 공채와 다른 경우, 또는 공고 본문 일부 확인이 필요해 참고용으로 남겨둘 가치가 있는 경우).

[표기 및 우대사항 규칙]
- 청년인턴(체험형/채용형) 공고인 경우 reason 맨 앞에 반드시 '[청년인턴] '을 붙일 것.
- '부분적합'인 경우 어떤 세부 조건 때문에 1순위가 아닌지 reason에 명확히 적을 것.
- 행정직 우대사항에 '사회조사분석사 2급' 또는 'ADsP' 자격증이 있으면 summary에 강조할 것.
"""

# ==========================================
# 2. 초기화 및 노션 / API 도우미
# ==========================================
gemini_client = genai.Client(api_key=GEMINI_KEY)
KST = timezone(timedelta(hours=9))

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}


def query_notion_db(payload: dict) -> dict:
    """노션 데이터베이스 조회 (라이브러리 버전 무관 안정 호출)"""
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
    """노션 데이터베이스에 새 행(페이지) 생성"""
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


def call_alio_post(url: str, payload: dict) -> dict:
    """잡알리오 POST API 호출"""
    headers = {"Accept": "application/json"}
    resp = requests.post(url, json=payload, headers=headers, timeout=25)

    if resp.status_code == 415 or resp.status_code >= 400:
        resp = requests.post(
            url,
            data=payload,
            params={"serviceKey": payload.get("serviceKey")},
            headers=headers,
            timeout=25,
        )

    data = resp.json()
    msg = str(data.get("resultMsg") or data.get("message") or "")
    if any(k in msg for k in ("필수", "파라미터", "키", "KEY", "Missing")):
        resp2 = requests.post(
            url,
            data=payload,
            params={"serviceKey": payload.get("serviceKey")},
            headers=headers,
            timeout=25,
        )
        if resp2.status_code == 200:
            try:
                data = resp2.json()
            except Exception:
                pass
    return data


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
    return [{"name": part.strip()} for part in str(raw_str).split(",") if part.strip()]


def is_database_empty() -> bool:
    """노션 DB에 실제 공고('공고 ID'가 있는 행)가 1건도 없는지 확인"""
    res = query_notion_db({
        "filter": {"property": "공고 ID", "rich_text": {"is_not_empty": True}},
        "page_size": 1,
    })
    return len(res.get("results", [])) == 0


def is_already_in_notion(notice_id: str) -> bool:
    """노션 DB의 '공고 ID' 열을 조회해 중복 등록 방지"""
    res = query_notion_db({
        "filter": {"property": "공고 ID", "rich_text": {"equals": str(notice_id)}}
    })
    return len(res.get("results", [])) > 0


def extract_items(data) -> list:
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    result = data.get("result")
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        return result.get("list") or result.get("items") or [result]
    return data.get("list") or data.get("data") or []


def extract_text_from_file(file_url: str, filename: str) -> str:
    file_url = normalize_url(file_url)
    if not file_url:
        return ""
    try:
        resp = requests.get(file_url, timeout=25)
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
        resp = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        return soup.get_text(separator="\n", strip=True)[:6000]
    except Exception:
        return ""


def analyze_with_gemini(title: str, inst: str, hire_type: str, full_text: str) -> dict:
    """Gemini 2.5 Flash 무료 모델로 적합/부분적합/부적합 판정 (무료 한도 보호 대기 포함)"""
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
  "summary": "1. 고용형태 및 채용직렬(행정직 세부 분야)\n2. 모집인원 및 근무지\n3. 지원자격 및 우대사항\n4. 전형절차 및 주요일정 순서로 깔끔하게 정리한 요약문"
}}
"""
    for attempt in range(3):
        try:
            response = gemini_client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json"),
            )
            time.sleep(4)  # 무료 티어 분당 요청 한도(RPM) 초과 방지
            return json.loads(response.text)
        except Exception as e:
            if "429" in str(e) and attempt < 2:
                print("AI 무료 호출 속도 제한 대기 중 (20초)...")
                time.sleep(20)
            else:
                raise


def upload_to_notion(item: dict, detail: dict, ai_result: dict, final_url: str):
    """노션 13개 속성에 맞춰 새 행 생성 ('부분적합'은 제목에도 별도 표시)"""
    notice_id = str(item.get("recrutPblntSn") or "")
    judgment = ai_result.get("judgment") or "부분적합"
    raw_title = item.get("recrutPbancTtl") or "제목 없음"

    display_title = f"[부분적합] {raw_title}" if judgment == "부분적합" else raw_title
    icon_emoji = "✅" if judgment == "적합" else "🔶"

    recrut_se = (item.get("recrutSeNm") or detail.get("recrutSeNm") or "신입").split(",")[0].strip()
    nope = item.get("recrutNope") if item.get("recrutNope") is not None else detail.get("recrutNope", 0)

    properties = {
        "공고명": {"title": [{"text": {"content": display_title}}]},
        "적합판정": {"select": {"name": judgment}},
        "지원상태": {"select": {"name": "검토전"}},
        "기관명": {"rich_text": [{"text": {"content": item.get("instNm") or ""}}]},
        "채용구분": {"select": {"name": recrut_se}},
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
                    "rich_text": [{"type": "text", "text": {"content": f"[{judgment}] {ai_result.get('reason', '')}"}}],
                    "icon": {"emoji": icon_emoji},
                },
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": ai_result.get("summary", "")[:2000]}}]
                },
            },
        ],
    })


def upload_empty_notice_to_notion(checked_count: int):
    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    today_label = now_kst.strftime("%m/%d")

    create_notion_page({
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "공고명": {"title": [{"text": {"content": f"📭 [{today_label}] 조건에 맞는 신규 공고 없음"}}]},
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
                    "rich_text": [{
                        "type": "text",
                        "text": {"content": f"{today_iso} 자동 점검 완료: 새로 확인된 공고 {checked_count}건 중 조건에 맞는 공고가 없었습니다."},
                    }],
                    "icon": {"emoji": "🔔"},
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
    cutoff_date = (now_kst - timedelta(days=3)).strftime("%Y-%m-%d")

    initial_run = is_database_empty()
    if initial_run:
        print("초기 실행 감지: 마감되지 않은 전체 진행 중 공고를 수집합니다.")
        max_pages = 10
    else:
        print("일일 실행 모드: 최근 3일 이내 등록된 신규 공고를 확인합니다.")
        max_pages = 2

    all_items = []
    for page in range(1, max_pages + 1):
        params = {**BASE_SEARCH_PARAMS, "pageNo": page}
        data = call_alio_post(ALIO_LIST_URL, params)
        page_items = extract_items(data)
        if not page_items:
            break
        all_items.extend(page_items)
        if len(page_items) < BASE_SEARCH_PARAMS["numOfRows"]:
            break

    print(f"API에서 조회된 목록 수: {len(all_items)}건")

    checked_count = 0
    uploaded_count = 0

    for item in all_items:
        notice_id = str(item.get("recrutPblntSn") or "")
        title = item.get("recrutPbancTtl") or ""
        inst = item.get("instNm") or ""
        reg_date = format_date(item.get("pbancBgngYmd"))
        end_date = format_date(item.get("pbancEndYmd"))
        ongoing_yn = str(item.get("ongoingYn") or "").upper()

        # 1) 이미 마감된 공고 제외
        if ongoing_yn == "N":
            continue
        if end_date and end_date < today_iso:
            continue

        # 2) 초기 실행이 아닐 때만 최근 3일 이전 공고 건너뜀
        if not initial_run and reg_date and reg_date < cutoff_date:
            continue

        # 3) 이미 노션에 올라간 공고 중복 제외
        if not notice_id or is_already_in_notion(notice_id):
            continue

        checked_count += 1

        # 상세 조회 API 호출
        detail = {}
        try:
            d_resp = call_alio_post(
                ALIO_DETAIL_URL,
                {"serviceKey": ALIO_KEY, "type": "json", "recrutPblntSn": notice_id},
            )
            detail_items = extract_items(d_resp)
            detail = detail_items[0] if detail_items else (d_resp if isinstance(d_resp, dict) else {})
        except Exception as e:
            print(f"상세 조회 실패 ({notice_id}): {e}")

        hire_type = item.get("hireTypeNmLst") or detail.get("hireTypeNmLst") or ""
        src_url = normalize_url(detail.get("srcUrl") or item.get("srcUrl") or "")
        final_url = src_url if src_url.startswith("http") else f"https://job.alio.go.kr/recruitview.do?idx={notice_id}"

        texts = [
            f"채용직무(NCS): {detail.get('ncsCdNmLst') or item.get('ncsCdNmLst') or ''}",
            f"학력조건: {detail.get('acbgCondNmLst') or item.get('acbgCondNmLst') or ''}",
            f"지원자격: {detail.get('aplyQlfcCn') or item.get('aplyQlfcCn') or ''}",
            f"우대내용: {detail.get('prefCn') or item.get('prefCn') or ''}",
            f"우대조건: {detail.get('prefCondCn') or item.get('prefCondCn') or ''}",
            f"전형절차: {detail.get('scrnprcdrMthdExpln') or item.get('scrnprcdrMthdExpln') or ''}",
            extract_text_from_url(src_url),
        ]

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
        print(f"[{inst}] {title} -> 판정: {judgment}")

        if judgment in ("적합", "부분적합"):
            upload_to_notion(item, detail, ai_result, final_url)
            uploaded_count += 1

    if uploaded_count == 0:
        print("조건에 맞는 신규 공고가 없어 노션에 알림을 기록합니다.")
        upload_empty_notice_to_notion(checked_count)
    else:
        print(f"총 {uploaded_count}건의 공고를 노션에 업로드했습니다.")


if __name__ == "__main__":
    main()
