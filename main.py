import os
import io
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
from notion_client import Client

# ==========================================
# 1. 사용자 설정 영역 (POST 방식 적용 완료)
# ==========================================
ALIO_KEY = os.environ["ALIO_API_KEY"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DB_ID = os.environ["NOTION_DB_ID"]

BASE_DOMAIN = "https://opendata.alio.go.kr"
ALIO_LIST_URL = f"{BASE_DOMAIN}/new/v1/recruit/list.do"
ALIO_DETAIL_URL = f"{BASE_DOMAIN}/new/v1/recruit/detail.do"

# 1차 API 필터: 서울 근무 + 신입 / 신입+경력만 조회 (고용형태 무관)
SEARCH_PARAMS = {
    "serviceKey": ALIO_KEY,
    "type": "json",
    "pageNo": 1,
    "numOfRows": 50,
    "workRgnLst": "R3010",         # 서울 근무
    "recrutSe": "R2010,R2030",     # 신입, 신입+경력
}

# 2차 AI(Gemini) 정밀 판별 조건
MY_CRITERIA = """
[필수 포함 조건]
1. 모집 분야에 '행정직'(일반행정, 사무행정, 경영지원, 기획/관리 등)이 반드시 포함되어 있어야 함.
   - 여러 직렬(보건직, 간호직, 기술직 등)이 함께 올라온 통합 공고라도, 지원 가능한 '행정직' 모집 분야가 포함되어 있다면 '적합'으로 판정할 것.
2. 고용형태는 무관(정규직, 계약직, 무기계약직, 청년인턴 모두 가능)하나, 청년인턴(체험형/채용형)인 경우 판정 사유 맨 앞에 반드시 '[청년인턴]'이라고 표기할 것.

[제외 조건 - 아래에만 해당하면 무조건 '부적합' 판정]
1. 행정직 없이 보건직, 간호직, 의료직, 연구직, 기술직, 전산직, 기능직 등 특수직만 채용하는 공고
2. 전체 모집 인원이 '고졸(고교졸업자)' 제한 채용으로만 구성된 특수 채용 공고
3. 전체 모집 인원이 '사회형평성 채용'(장애인, 보훈/국가유공자, 저소득층, 자립준비청년 등 제한경쟁)으로만 구성된 특별 채용 공고

[우대사항 체크]
- 행정직 지원 자격 및 우대사항에 '사회조사분석사 2급' 또는 'ADsP' 자격증 우대 내용이 있으면 요약에 강조할 것.
"""

# ==========================================
# 2. 초기화 및 데이터 변환 도우미
# ==========================================
gemini_client = genai.Client(api_key=GEMINI_KEY)
notion = Client(auth=NOTION_TOKEN)
KST = timezone(timedelta(hours=9))


def call_alio_post(url: str, payload: dict) -> dict:
    """잡알리오 POST API 호출 (JSON 본문 및 Form 전송 자동 대응)"""
    headers = {"Accept": "application/json"}

    # 1순위: JSON Body 방식으로 POST 요청
    resp = requests.post(url, json=payload, headers=headers, timeout=25)

    # 서버가 Form 방식(415 등)을 요구하거나 JSON 파싱이 안 될 경우 Form + Query 방식으로 재시도
    if resp.status_code == 415 or resp.status_code >= 400:
        resp = requests.post(
            url,
            data=payload,
            params={"serviceKey": payload.get("serviceKey")},
            headers=headers,
            timeout=25
        )

    print(f"API 호출({url.split('/')[-1]}) 상태코드: {resp.status_code}")
    try:
        data = resp.json()
    except Exception:
        print("JSON 파싱 실패 응답 원문:", resp.text[:500])
        raise

    # JSON으로 보냈을 때 필수 파라미터 누락 메시지가 오면 Form 방식으로 한 번 더 시도
    msg = str(data.get("resultMsg") or data.get("message") or "")
    if any(k in msg for k in ("필수", "파라미터", "키", "KEY", "Missing")):
        resp2 = requests.post(
            url,
            data=payload,
            params={"serviceKey": payload.get("serviceKey")},
            headers=headers,
            timeout=25
        )
        if resp2.status_code == 200:
            try:
                data = resp2.json()
            except Exception:
                pass

    return data


def normalize_url(url: str) -> str:
    """상대경로(/new/...)로 내려오는 URL에 도메인을 자동으로 붙여줌"""
    if not url:
        return ""
    url = str(url).strip()
    if url.startswith("/"):
        return f"{BASE_DOMAIN}{url}"
    return url


def format_date(raw_date: str):
    """YYYYMMDD 또는 YYYY-MM-DD 문자열을 노션 날짜 형식(YYYY-MM-DD)으로 변환"""
    if not raw_date:
        return None
    digits = "".join(ch for ch in str(raw_date) if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return None


def to_multi_select(raw_str: str) -> list:
    """쉼표로 구분된 문자열을 노션 다중 선택 형식으로 변환"""
    if not raw_str:
        return []
    return [{"name": part.strip()} for part in str(raw_str).split(",") if part.strip()]


def is_already_in_notion(notice_id: str) -> bool:
    """노션 DB의 '공고 ID' 열을 조회해 중복 등록 방지"""
    res = notion.databases.query(
        database_id=NOTION_DB_ID,
        filter={"property": "공고 ID", "rich_text": {"equals": str(notice_id)}}
    )
    return len(res.get("results", [])) > 0


def extract_items(data) -> list:
    """API 응답 JSON 구조에서 공고 리스트를 안전하게 추출"""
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
    """PDF, HWPX, HWP 첨부파일 다운로드 및 본문 텍스트 추출"""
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
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                pdf_path = os.path.join(tmpdir, "input.pdf")
                if os.path.exists(pdf_path):
                    reader = PdfReader(pdf_path)
                    return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as e:
        print(f"첨부파일 파싱 건너뜀 ({filename}): {e}")
    return ""


def extract_text_from_url(url: str) -> str:
    """외부 공고 상세 링크 웹페이지 본문 텍스트 추출"""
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
    """Gemini 2.5 Flash 무료 모델로 적합/보류/부적합 판정 및 핵심 요약"""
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
  "judgment": "적합" 또는 "보류" 또는 "부적합" (조건에 맞으면 "적합", 공고문이 이미지라 본문 확인이 불가하거나 일부 애매하면 "보류", 제외 조건에 해당하면 "부적합"),
  "reason": "판정 사유 요약 (1~2문장, 청년인턴 공고일 경우 맨 앞에 '[청년인턴] ' 표기)",
  "summary": "1. 고용형태 및 채용직렬(행정직 세부 분야)\n2. 모집인원 및 근무지\n3. 지원자격 및 우대사항\n4. 전형절차 및 주요일정 순서로 깔끔하게 정리한 요약문"
}}
"""
    response = gemini_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json")
    )
    return json.loads(response.text)


def upload_to_notion(item: dict, detail: dict, ai_result: dict, final_url: str):
    """노션 13개 속성에 맞춰 새 행(페이지) 생성"""
    notice_id = str(item.get("recrutPblntSn") or "")
    recrut_se = (item.get("recrutSeNm") or detail.get("recrutSeNm") or "신입").split(",")[0].strip()
    nope = item.get("recrutNope") if item.get("recrutNope") is not None else detail.get("recrutNope", 0)

    properties = {
        "공고명": {"title": [{"text": {"content": item.get("recrutPbancTtl") or "제목 없음"}}]},
        "적합판정": {"select": {"name": ai_result.get("judgment") or "보류"}},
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

    notion.pages.create(
        parent={"database_id": NOTION_DB_ID},
        properties=properties,
        children=[
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": [{"type": "text", "text": {"content": f"[{ai_result.get('judgment')}] {ai_result.get('reason', '')}"}}],
                    "icon": {"emoji": "📌"}
                }
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": ai_result.get("summary", "")[:2000]}}]
                }
            }
        ]
    )


def upload_empty_notice_to_notion(checked_count: int):
    """조건에 맞는 신규 공고가 0건일 때 노션에 상태 알림 행 생성"""
    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    today_label = now_kst.strftime("%m/%d")

    notion.pages.create(
        parent={"database_id": NOTION_DB_ID},
        properties={
            "공고명": {"title": [{"text": {"content": f"📭 [{today_label}] 조건에 맞는 신규 공고 없음"}}]},
            "적합판정": {"select": {"name": "알림"}},
            "지원상태": {"select": {"name": "패스"}},
            "기관명": {"rich_text": [{"text": {"content": "자동화 시스템 알림"}}]},
            "등록일": {"date": {"start": today_iso}},
        },
        children=[
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "rich_text": [{
                        "type": "text",
                        "text": {"content": f"{today_iso} 자동 점검 완료: 새로 확인된 공고 {checked_count}건 중 지원 조건에 맞는 공고가 없었습니다."}
                    }],
                    "icon": {"emoji": "🔔"}
                }
            }
        ]
    )


# ==========================================
# 3. 메인 실행 로직
# ==========================================
def main():
    now_kst = datetime.now(KST)
    cutoff_date = (now_kst - timedelta(days=3)).strftime("%Y-%m-%d")

    data = call_alio_post(ALIO_LIST_URL, SEARCH_PARAMS)
    items = extract_items(data)
    print(f"API에서 가져온 전체 목록 수: {len(items)}건")
    if not items:
        print("목록이 비어 있습니다. 응답 데이터 참고:", json.dumps(data, ensure_ascii=False)[:400])

    checked_count = 0
    uploaded_count = 0

    for item in items:
        notice_id = str(item.get("recrutPblntSn") or "")
        title = item.get("recrutPbancTtl") or ""
        inst = item.get("instNm") or ""
        reg_date = format_date(item.get("pbancBgngYmd"))

        # 최근 3일 이전 공고는 건너뜀
        if reg_date and reg_date < cutoff_date:
            continue

        if not notice_id or is_already_in_notion(notice_id):
            continue

        checked_count += 1

        # 상세 조회 API 호출 (POST)
        detail = {}
        try:
            d_resp = call_alio_post(
                ALIO_DETAIL_URL,
                {"serviceKey": ALIO_KEY, "type": "json", "recrutPblntSn": notice_id}
            )
            detail_items = extract_items(d_resp)
            detail = detail_items[0] if detail_items else (d_resp if isinstance(d_resp, dict) else {})
        except Exception as e:
            print(f"상세 조회 실패 ({notice_id}): {e}")

        hire_type = item.get("hireTypeNmLst") or detail.get("hireTypeNmLst") or ""
        src_url = normalize_url(detail.get("srcUrl") or item.get("srcUrl") or "")
        final_url = src_url if src_url.startswith("http") else f"https://job.alio.go.kr/recruitview.do?idx={notice_id}"

        # 1) API 기본 텍스트 수집
        texts = [
            f"채용직무(NCS): {detail.get('ncsCdNmLst') or item.get('ncsCdNmLst') or ''}",
            f"학력조건: {detail.get('acbgCondNmLst') or item.get('acbgCondNmLst') or ''}",
            f"지원자격: {detail.get('aplyQlfcCn') or item.get('aplyQlfcCn') or ''}",
            f"우대내용: {detail.get('prefCn') or item.get('prefCn') or ''}",
            f"우대조건: {detail.get('prefCondCn') or item.get('prefCondCn') or ''}",
            f"전형절차: {detail.get('scrnprcdrMthdExpln') or item.get('scrnprcdrMthdExpln') or ''}",
            extract_text_from_url(src_url)
        ]

        # 2) 첨부파일(공고문 A, 직무기술서 C 등) 텍스트 추출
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
        judgment = ai_result.get("judgment") or "보류"
        print(f"[{inst}] {title} -> 판정: {judgment}")

        if judgment in ("적합", "보류"):
            upload_to_notion(item, detail, ai_result, final_url)
            uploaded_count += 1

    # 신규 적합 공고가 1건도 없을 경우 노션에 알림 줄 추가
    if uploaded_count == 0:
        print("조건에 맞는 신규 공고가 없어 노션에 알림을 기록합니다.")
        upload_empty_notice_to_notion(checked_count)
    else:
        print(f"총 {uploaded_count}건의 신규 공고를 노션에 업로드했습니다.")


if __name__ == "__main__":
    main()
