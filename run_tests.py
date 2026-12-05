"""로컬 검증: 5개 시나리오 × (5회 재실행 일관성 · 기대값 대조 · ICS 바이트 동일) + MCP stdio 왕복.

실행:  python run_tests.py
결과:  out/report.md, out/{id}_summary.json, out/{id}.ics, out/{id}_kakao.txt
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from chaenggim import __version__, agent, extract, tools, util  # noqa: E402
from chaenggim import ics as ics_mod  # noqa: E402
from chaenggim import server as srv  # noqa: E402

BASE = "2026-12-01"
RUNS = 5
OUT = os.path.join(HERE, "out")


def _version_at_least(*parts: int) -> bool:
    """현재 버전이 주어진 버전 이상인가.

    과거 릴리스에서 넣은 '버전 확인' 항목이 이후 버전에서도 뜻을 잃지 않게 한다(v1.11).
    """
    try:
        cur = tuple(int(x) for x in __version__.split("."))
    except ValueError:
        return False
    return cur >= tuple(parts)

SAMPLES = [
    ("s1", "s1_유치원_가정통신문.txt", "유치원 가정통신문(현장학습)"),
    ("s2", "s2_공모전_요강.txt", "공모전 요강"),
    ("s3", "s3_지원사업_공고.txt", "지자체 지원사업 공고"),
    ("s4", "s4_어린이집_알림장.txt", "어린이집 알림장(키즈노트)"),
    ("s5", "s5_초등학교_가정통신문.txt", "초등학교 가정통신문(e알리미)"),
]


def read(name: str) -> str:
    with open(os.path.join(HERE, "samples", name), encoding="utf-8") as f:
        return f.read()


def find_event(result, label_kw=None, date=None):
    for e in result.get("events") or []:
        if label_kw and label_kw not in e["label"]:
            continue
        if date and e["start"] != date:
            continue
        return e
    return None


def ics_span(result, label_kw):
    """ICS에서 해당 일정의 (DTSTART, DTEND) 값을 꺼낸다(폴딩 해제)."""
    ics = result["ics"].replace("\r\n ", "")
    for block in ics.split("BEGIN:VEVENT")[1:]:
        summ = re.search(r"SUMMARY:(.*)", block)
        if not summ or label_kw not in summ.group(1):
            continue
        ds = re.search(r"DTSTART[^:]*:(\S+)", block)
        de = re.search(r"DTEND[^:]*:(\S+)", block)
        if ds and de:
            return ds.group(1).strip(), de.group(1).strip()
    return None, None


def payment_note(result, label_kw=""):
    for it in (result.get("checklist") or {}).get("items", []):
        if it["category"] == "납부" and label_kw in it["label"]:
            return it.get("note")
    return None


def checks_s1(r):
    ev = r["events"]
    return [
        ("문서 유형 = 학부모 안내문", r["document"]["doc_type"] == "school_notice"),
        ("제목에 '현장학습' 포함", "현장학습" in r["document"]["title"]),
        ("행사 12/9 09:00~15:30", bool(find_event(r, date="2026-12-09")) and find_event(r, date="2026-12-09")["start_time"] == "09:00" and find_event(r, date="2026-12-09")["end_time"] == "15:30"),
        ("제출 마감 12/2 17:00 (제출·마감)", bool(find_event(r, date="2026-12-02")) and find_event(r, date="2026-12-02")["kind"] == "submission" and find_event(r, date="2026-12-02")["start_time"] == "17:00"),
        ("납부 12/4 15:00 (납부)", bool(find_event(r, date="2026-12-04")) and find_event(r, date="2026-12-04")["kind"] == "payment"),
        ("우천 순연 12/16 별도 일정", bool(find_event(r, date="2026-12-16"))),
        ("제출서류 3건", r["stats"]["documents"] == 3),
        ("준비물·복장 5건 이상", r["stats"]["supplies"] >= 5),
        ("참가비 12,000원", any(c["amount"] == 12000 for c in r["costs"])),
        ("체크리스트에 서류·납부·준비물 모두 포함", set(r["checklist"]["counts"].keys()) >= {"서류", "납부", "준비물"}),
        ("D-day: 12/2 = D-1", (find_event(r, date="2026-12-02") or {}).get("d_day") == "D-1"),
        ("각 줄 기간(~) 오인 없음(일정 4건)", len(ev) == 4),
        ("계좌이체 납부 안내 = '입금 후 확인증 보관'", payment_note(r, "참가비") == "입금 후 확인증 보관"),
    ]


def checks_s2(r):
    app = find_event(r, label_kw="접수")
    return [
        ("문서 유형 = 공모전 요강", r["document"]["doc_type"] == "contest"),
        ("접수 기간 12/1~12/20 한 건", bool(app) and app["start"] == "2026-12-01" and app["end"] == "2026-12-20"),
        ("접수 시작 10:00 / 마감 18:00", bool(app) and app["start_time"] == "10:00" and app["end_time"] == "18:00"),
        ("결과 발표 2027-01-08 (연도 넘김)", bool(find_event(r, label_kw="결과 발표")) and find_event(r, label_kw="결과 발표")["start"] == "2027-01-08"),
        ("시상식 2027-01-15", bool(find_event(r, label_kw="시상식")) and find_event(r, label_kw="시상식")["start"] == "2027-01-15"),
        ("심사 기간 12/23~12/26", bool(find_event(r, label_kw="예선")) and find_event(r, label_kw="예선")["end"] == "2026-12-26"),
        ("제출물(서류) 4건", r["stats"]["documents"] == 4),
        ("상금 300만·100만 원", sorted(b["amount"] for b in r["benefits"]) == [1000000, 3000000]),
        ("유의사항에 '다른 공모전' 포함", any("다른 공모전" in c for c in r["cautions"])),
        ("D-day: 12/20 = D-19", (app or {}).get("d_day") == "D-19"),
    ]


def checsk_s3(r):
    app = find_event(r, label_kw="신청 기간")
    work = find_event(r, label_kw="공사")
    return [
        ("문서 유형 = 지원사업 공고", r["document"]["doc_type"] == "grant"),
        ("신청 기간 12/7~12/18", bool(app) and app["start"] == "2026-12-07" and app["end"] == "2026-12-18"),
        ("제출서류 4건", r["stats"]["documents"] == 4),
        ("선정 발표 12/30", bool(find_event(r, label_kw="선정 발표")) and find_event(r, label_kw="선정 발표")["start"] == "2026-12-30"),
        ("사업 시행 1/12~2/27 (부터·까지)", bool(work) and work["start"] == "2027-01-12" and work["end"] == "2027-02-27"),
        ("신청 자격 3건 이상", r["stats"]["eligibility"] >= 3),
        ("지원 금액 200만 원(혜택)", any(b["amount"] == 2000000 for b in r["benefits"])),
        ("납부 항목 없음(이 문서는 자부담만 언급)", r["stats"]["payments"] == 0),
        ("기간 일정 캘린더: 12/07~12/18이 마지막 날까지 걸침", ics_span(r, "신청 기간") == ("20261207", "20261219")),
    ]


def checks_s4(r):
    trip = find_event(r, date="2026-12-10")
    return [
        ("문서 유형 = 학부모 안내문", r["document"]["doc_type"] == "school_notice"),
        ("제목에 '알림장' 포함", "알림장" in r["document"]["title"]),
        ("발신처 = ○○어린이집", r["document"]["issuer"] == "○○어린이집"),
        ("견학 12/10 09:30~14:00 (행사)",
         bool(trip) and trip["kind"] == "event" and trip["start_time"] == "09:30" and trip["end_time"] == "14:00"),
        ("제출 기한 12/8 16:00 (제출·마감)",
         bool(find_event(r, date="2026-12-08")) and find_event(r, date="2026-12-08")["kind"] == "submission"
         and find_event(r, date="2026-12-08")["start_time"] == "16:00"),
        ("납부 12/5 10:00 (납부)",
         bool(find_event(r, date="2026-12-05")) and find_event(r, date="2026-12-05")["kind"] == "payment"),
        ("하원 변경 신청 12/11 18:00 (신청·접수)",
         bool(find_event(r, date="2026-12-11")) and find_event(r, date="2026-12-11")["kind"] == "application"),
        ("우천 순연 12/17 별도 일정", bool(find_event(r, date="2026-12-17"))),
        ("제출서류 3건", r["stats"]["documents"] == 3),
        ("준비물 5건·복장 2건",
         sum(1 for i in r["items"] if i["category"] == "준비물") == 5
         and sum(1 for i in r["items"] if i["category"] == "복장") == 2),
        ("보육료 320,000원", any(c["amount"] == 320000 for c in r["costs"])),
        ("자동이체 납부 안내 = '출금일 전 계좌 잔액 확인'", payment_note(r, "보육료") == "출금일 전 계좌 잔액 확인"),
        ("'12월 2주차'를 날짜로 오인하지 않음(일정 5건)", len(r["events"]) == 5),
        ("D-day: 12/8 = D-7", (find_event(r, date="2026-12-08") or {}).get("d_day") == "D-7"),
    ]


def checks_s5(r):
    signup = find_event(r, label_kw="수강 신청")
    term = find_event(r, label_kw="수업 기간")
    trip = find_event(r, date="2026-12-16")
    return [
        ("문서 유형 = 학부모 안내문", r["document"]["doc_type"] == "school_notice"),
        ("제목에 '방과후학교' 포함", "방과후학교" in r["document"]["title"]),
        ("발신처 = ○○초등학교", r["document"]["issuer"] == "○○초등학교"),
        ("방과후 수강신청 12/8 10:00~12/12 18:00 한 건",
         bool(signup) and signup["start"] == "2026-12-08" and signup["end"] == "2026-12-12"
         and signup["start_time"] == "10:00" and signup["end_time"] == "18:00" and signup["kind"] == "application"),
        ("수업 기간 12/29~2027/01/22 (수업·해 넘김)",
         bool(term) and term["start"] == "2026-12-29" and term["end"] == "2027-01-22" and term["kind"] == "class"),
        ("현장체험학습 12/16 08:30~16:00",
         bool(trip) and trip["start_time"] == "08:30" and trip["end_time"] == "16:00"),
        ("제출 기한 12/11 17:00 (제출·마감)",
         bool(find_event(r, date="2026-12-11")) and find_event(r, date="2026-12-11")["kind"] == "submission"),
        ("스쿨뱅킹 출금 12/15 (납부)",
         bool(find_event(r, date="2026-12-15")) and find_event(r, date="2026-12-15")["kind"] == "payment"),
        ("제출서류 3건", r["stats"]["documents"] == 3),
        ("준비물 5건·복장 2건",
         sum(1 for i in r["items"] if i["category"] == "준비물") == 5
         and sum(1 for i in r["items"] if i["category"] == "복장") == 2),
        ("참가비 15,000원", any(c["amount"] == 15000 for c in r["costs"])),
        ("스쿨뱅킹 납부 안내 = '출금일 전 계좌 잔액 확인'", payment_note(r, "참가비") == "출금일 전 계좌 잔액 확인"),
        ("기간 일정 캘린더: 12/29~2027/01/22가 마지막 날까지 걸침",
         ics_span(r, "수업 기간") == ("20261229", "20270123")),
        ("일정 5건", len(r["events"]) == 5),
    ]


CHECKERS = {"s1": checks_s1, "s2": checks_s2, "s3": checsk_s3, "s4": checks_s4, "s5": checks_s5}

# --- v1.2 신규 기능 검증용 문서 -------------------------------------------------
# s4(어린이집 알림장)를 '수정 알림장'으로 바꿔 diff_notices를 확인한다.
DIFF_NEW = """[키즈노트] ○○어린이집 2026년 12월 2주차 알림장 (수정 안내)

햇살반 학부모님, 안녕하세요.
이번 주 가을 견학과 제출 서류, 하원 변경 신청을 아래와 같이 안내드립니다.

1. 견학 일정: 2026. 12. 11.(금) 10:00 ~ 15:00
2. 견학 장소: 수원 어린이생태체험관 (집결: 어린이집 앞 주차장 09:10)
3. 대상: 햇살반 원아 18명
4. 준비물: 도시락, 물통, 여벌옷 1벌, 낮잠이불
5. 복장: 활동하기 편한 긴팔·긴바지, 운동화
6. 제출서류: 견학 참가 동의서 1부, 투약의뢰서 1부, 알레르기 조사서 1부, 비상연락처 확인서 1부
7. 제출 기한: 2026. 12. 8.(화) 16:00까지 담임 선생님께 제출
8. 하원 변경 신청: 2026. 12. 10.(목) 17:00까지 키즈노트로 신청
9. 납부 기한: 2026. 12. 5.(토) 10:00 자동이체 출금
10. 12월 보육료: 350,000원 (자동이체)
11. 주의사항
   - 투약의뢰서 없이 약을 보내면 투약할 수 없습니다.
   - 하원 시간 변경은 당일 오전 10시까지 알려 주세요.
   - 견학 당일 우천 시 일정이 12. 17.(목)로 순연됩니다.
12. 문의: 햇살반 담임 031-000-0000

○○어린이집 원장
"""

# '신청' 없이 '변경'만 있는 줄 + '학부모 상담 주간' 분류 확인용
CHANGE_TEXT = """[키즈노트] ○○어린이집 알림장

하원 시간 변경: 12. 9.(수) 16:00까지 키즈노트로 알려 주세요.
학부모 상담 주간: 2026. 12. 15.(화) ~ 12. 19.(토)
"""

TOOL_NAMES = ["analyze_notice", "parse_notice", "extract_deadlines", "build_checklist", "export_ics_calendar"]
EXPECTED_TOOLS = 7
SIZE_LIMIT = 2000
DIFF_SIZE_LIMIT = 1400

# --- v1.3 검증용 문서 ----------------------------------------------------
SLASH_TEXT = """[키즈노트] ○○어린이집 알림장

하원 시간 변경: 12/9 16:00까지 키즈노트로 알려 주세요.
2026/12/15 오후 2시 견학 사진 촬영이 있습니다.
"""

LEAD_TEXT = """[급식 안내] ○○초등학교 12월 식단

12월 11일 금요일 우유급식비 납부
12월 16일 화요일 학부모 상담 주간 시작
"""

REL_TEXT = """[안내] ○○초등학교 체험학습

2026. 12. 10.(목) 14:00 학부모 참관 수업
참관 신청: 당일 오전 9시까지 접수
준비물 제출: 내일까지 담임 선생님께 제출
다음 주 월요일 09:30 학교운영위원회 회의
이번 주 금요일까지 참가비 5,000원 납부
오늘 18:00까지 회신서 제출
오늘의 날씨가 맑겠습니다.
"""

LINK_TEXT = """[공모전] ○○시 청년 아이디어 공모전 요강

접수 기간: 2026. 12. 5.(토) 10:00 ~ 2026. 12. 20.(일) 18:00
참가 신청: https://forms.gle/AbCdEf123456 에서 신청서 작성
참가비: 10,000원 (○○은행 123-456-789012 예금주 ○○재단)
제출서류: 신청서 1부, 기획서 1부
제출 기한: 12/20 18:00까지 이메일 제출
"""

# --- v1.5 검증용 문서 ----------------------------------------------------
# 두 글자 일정명(견학·소풍·상담·개학) + 날짜 선행 줄
TWO_CHAR_TEXT = """[안내] ○○유치원 알림장

오늘도 아이들이 즐겁게 놀았어요.
12/10 견학
12/12 소풍
12/15 상담
12/20 개학
"""

# 계좌 마스킹·전화번호 오인 확인
MASK_TEXT = """[안내] ○○재단 어린이 그림 공모전

접수 기간: 2026. 12. 5.(토) ~ 2026. 12. 20.(일) 18:00
참가비: 10,000원 (○○은행 123-456-789012 예금주 ○○재단)
납부 문의: 031-123-4567
제출서류: 참가 신청서 1부
"""

# 기준일(2026-12-05 토요일)에서 '이번 주 금요일'은 이미 지난 날(12/04)
PAST_REL_TEXT = """[안내] ○○초등학교 참가 안내

이번 주 금요일까지 참가비 5,000원 납부
제출서류: 참가 동의서 1부
"""

# 연도가 모두 명시된 문서 — '연도 표기가 없는 일정' 경고가 붙으면 오집계
YEAR_TEXT = """[안내] ○○유치원 현장학습 안내

2026. 12. 10.(목) 09:00 현장학습
우천 시 2026. 12. 17.(목)로 순연
내일까지 참가 동의서 제출
"""

# 행사장과 집결지가 다른 줄에 적힌 문서
VENUE_SPLIT_TEXT = """[공모전] ○○시 청년 아이디어 공모전

행사 장소: 수원시청 대강당
집결 장소: 수원역 3번 출구
접수 기간: 2026. 12. 5.(토) ~ 2026. 12. 20.(일) 18:00
제출서류: 참가 신청서 1부
"""

VENUE_SPLIT_NEW = VENUE_SPLIT_TEXT.replace(
    "행사 장소: 수원시청 대강당", "행사 장소: 수원컨벤션센터 컨벤션홀"
).replace("집결 장소: 수원역 3번 출구", "집결 장소: 수원역 4번 출구")


def tool_sizes() -> list[list]:
    """샘플별·도구별 응답 길이(JSON 글자 수). 에이전트에게 돌아가는 값 그대로 잰다."""
    rows = []
    for sid, fname, _label in SAMPLES:
        text = read(fname)
        sizes = {}
        for name in TOOL_NAMES:
            res = tools.call_tool(name, {"text": text, "base_date": BASE})
            sizes[name] = len(json.dumps(res, ensure_ascii=False))
        rows.append([sid, sizes])
    return rows


def extra_checks() -> tuple[list[tuple[str, bool]], list[list]]:
    checks: list[tuple[str, bool]] = []
    s4_text = read(SAMPLES[3][1])
    s5_text = read(SAMPLES[4][1])

    # 1) 문장 인식 보완
    ex = tools.call_tool("extract_deadlines", {"text": CHANGE_TEXT, "base_date": BASE})
    ch = find_event(ex, "하원")
    week = find_event(ex, "상담 주간")
    checks.append(("'하원 시간 변경'(신청 글자 없음)을 변경·마감으로 인식",
                   bool(ch) and ch["kind"] == "변경" and ch.get("deadline") is True))
    checks.append(("'하원 시간 변경' D-day = D-8 (12/9 16:00)", bool(ch) and ch["d_day"] == "D-8"))
    checks.append(("'학부모 상담 주간' kind = 행사(설명회 아님)", bool(week) and week["kind"] == "행사"))
    cl_ex = tools.call_tool("build_checklist", {"text": CHANGE_TEXT, "base_date": BASE})
    checks.append(("'변경' 마감이 체크리스트 기한으로 배정됨",
                   any(it.get("due") == "12/09 16:00" for it in cl_ex.get("items", []))))

    # 2) diff_notices — 바뀐 점 찾기
    d = tools.call_tool("diff_notices", {"old_text": s4_text, "new_text": DIFF_NEW, "base_date": BASE})
    changed = {c["label"]: c["changes"] for c in d["events"]["changed"]}
    checks.append(("diff: 구조화 JSON 반환(ok)", d.get("ok") is True))
    checks.append(("diff: 견학 날짜 변경 12/10 → 12/11",
                   any("2026-12-10 → 2026-12-11" in c for c in changed.get("견학 일정", []))))
    checks.append(("diff: 견학 시간 변경 09:30~14:00 → 10:00~15:00",
                   any("09:30~14:00 → 10:00~15:00" in c for c in changed.get("견학 일정", []))))
    checks.append(("diff: 하원 변경 신청 날짜 변경 12/11 → 12/10",
                   any("2026-12-11 → 2026-12-10" in c for c in changed.get("하원 변경 신청", []))))
    pay = d["payments"]["changed"]
    checks.append(("diff: 보육료 320,000원 → 350,000원",
                   len(pay) == 1 and pay[0]["before"] == "320,000원" and pay[0]["after"] == "350,000원"))
    checks.append(("diff: 준비물 '개인 우비' 삭제", "개인 우비" in d["supplies"]["removed"]))
    checks.append(("diff: 서류 '비상연락처 확인서' 추가",
                   any("비상연락처" in x for x in d["documents"]["added"])))
    checks.append(("diff: 변경 5가지 집계", d["change_count"] == 5))
    checks.append(("diff: 한 줄 요약 문구", d["summary"].startswith("달라진 점 5가지")))
    checks.append(("diff: 응답 길이 <= %d자" % DIFF_SIZE_LIMIT,
                   len(json.dumps(d, ensure_ascii=False)) <= DIFF_SIZE_LIMIT))

    # 3) diff_notices — 같은 문서면 변경 0건, 재실행 동일
    same = [tools.call_tool("diff_notices", {"old_text": s4_text, "new_text": s4_text, "base_date": BASE})
            for _ in range(3)]
    checks.append(("diff: 같은 문서 비교 → 변경 0건", same[0]["change_count"] == 0))
    checks.append(("diff: 3회 재실행 결과(지문) 동일", len({x["fingerprint"] for x in same}) == 1))

    # 4) 도구 응답 경량화(잘림 해결)
    rows = tool_sizes()
    over = [f"{sid}:{name} {sizes[name]:,}자" for sid, sizes in rows for name in TOOL_NAMES
            if sizes[name] > SIZE_LIMIT]
    checks.append((f"모든 도구 응답 <= {SIZE_LIMIT:,}자 (샘플 5종 × 도구 4종)", not over))
    no_source = all(
        '"source": ' not in json.dumps(tools.call_tool(name, {"text": s5_text, "base_date": BASE}), ensure_ascii=False)
        for name in TOOL_NAMES
    )
    checks.append(("경량 응답에 근거 인용문(source) 미포함", no_source))

    # 5) 캘린더 내보내기 모드
    default = tools.call_tool("export_ics_calendar", {"text": s5_text, "base_date": BASE})
    checks.append(("export 기본: ICS 원문 미포함(ics_hint만)",
                   "ics" not in default and "ics_hint" in default))
    checks.append(("export 기본: 구글 링크 5건·카톡 문구 포함",
                   len(default["google_links"]) == 5 and "📌" in default["kakao_text"]))
    comp = tools.call_tool("export_ics_calendar", {"text": s5_text, "base_date": BASE, "ics": "compact"})
    comp2 = tools.call_tool("export_ics_calendar", {"text": s5_text, "base_date": BASE, "ics": "compact"})
    full = tools.call_tool("export_ics_calendar", {"text": s5_text, "base_date": BASE, "ics": "full"})
    ics_chk = validate_ics(comp["ics"])
    checks.append(("export compact: VEVENT 5건·필수 속성·폴딩 정상",
                   ics_chk["events"] == 5 and ics_chk["complete"] == 5 and ics_chk["fold_ok"] and ics_chk["crlf"]))
    checks.append(("export compact: 알림(VALARM) 없이 경량", "VALARM" not in comp["ics"]))
    checks.append(("export compact: 재실행 바이트 동일", comp["ics"] == comp2["ics"]))
    checks.append(("export full: 근거 인용 포함", "근거:" in full["ics"]))
    checks.append(("export compact < full 길이", len(comp["ics"]) < len(full["ics"])))
    return checks, rows


def v13_checks() -> list[tuple[str, bool]]:
    """v1.3 — 버그 수정 6건 + 신규 기능 5건 검증."""
    checks: list[tuple[str, bool]] = []
    s1_text = read(SAMPLES[0][1])
    s4_text = read(SAMPLES[3][1])

    # 1) 슬래시 날짜
    ex = tools.call_tool("extract_deadlines", {"text": SLASH_TEXT, "base_date": BASE})
    ch = find_event(ex, "하원")
    shot = find_event(ex, "견학")
    checks.append(("버그1: '12/9' 슬래시 날짜 → 2026-12-09 16:00 인식",
                   bool(ch) and ch["when"].startswith("2026-12-09 16:00")))
    checks.append(("버그1: '12/9'가 변경·마감(D-8)으로 잡힘",
                   bool(ch) and ch["kind"] == "변경" and ch.get("deadline") is True and ch["d_day"] == "D-8"))
    checks.append(("버그1: 연도 포함 '2026/12/15'도 인식(오후 2시 → 14:00)",
                   bool(shot) and shot["when"].startswith("2026-12-15 14:00")))

    # 2) 날짜 선행 줄
    ed = tools.call_tool("extract_deadlines", {"text": LEAD_TEXT, "base_date": BASE})
    milk = find_event(ed, "우유급식비")
    week = find_event(ed, "상담 주간")
    checks.append(("버그2: '12월 11일 금요일 우유급식비 납부' → 일정명 '우유급식비 납부'",
                   bool(milk) and milk["label"] == "우유급식비 납부"))
    checks.append(("버그2: 날짜 12/11·종류 납부·마감 true",
                   bool(milk) and milk["when"].startswith("2026-12-11")
                   and milk["kind"] == "납부" and milk.get("deadline") is True))
    checks.append(("버그2: 날짜 선행 줄이어도 윗줄 제목을 가져오지 않음(상담 주간)",
                   bool(week) and week["label"] == "학부모 상담 주간 시작"))

    # 3) analysis 재사용 파이프라인
    parsed = tools.call_tool("parse_notice", {"text": s4_text, "base_date": BASE})
    direct = tools.call_tool("extract_deadlines", {"text": s4_text, "base_date": BASE})
    reuse = tools.call_tool("extract_deadlines", {"analysis": parsed, "base_date": BASE})
    same = [tuple(e[k] for k in ("label", "when", "d_day")) for e in direct["events"]] == [
        tuple(e[k] for k in ("label", "when", "d_day")) for e in (reuse.get("events") or [])]
    checks.append(("버그3: parse_notice 결과를 analysis로 → ValueError 없이 같은 일정 5건",
                   reuse.get("ok") is True and same and len(reuse["events"]) == 5))
    c_reuse = tools.call_tool("build_checklist", {"analysis": parsed, "base_date": BASE})
    checks.append(("버그3: parse_notice 결과로 체크리스트도 이어서 생성",
                   c_reuse.get("ok") is True and c_reuse.get("total", 0) > 0))
    one = tools.call_tool("analyze_notice", {"text": s4_text, "base_date": BASE})
    e2 = tools.call_tool("extract_deadlines", {"analysis": one, "base_date": BASE})
    checks.append(("버그3: analyze_notice·extract_deadlines 결과도 analysis로 재사용",
                   e2.get("ok") is True and len(e2["events"]) >= 2))

    # 4) export 중복 연산 제거 (ics_mod.build 호출 횟수)
    orig_build = ics_mod.build
    counter = {"n": 0}

    def _spy(*a, **kw):
        counter["n"] += 1
        return orig_build(*a, **kw)

    ics_mod.build = _spy
    try:
        calls = {}
        for mode in ("none", "compact", "full"):
            counter["n"] = 0
            tools.call_tool("export_ics_calendar", {"text": s1_text, "base_date": BASE, "ics": mode})
            calls[mode] = counter["n"]
    finally:
        ics_mod.build = orig_build
    checks.append(("버그4: export_ics_calendar가 ics 모드별로 ICS를 1회만 계산", set(calls.values()) == {1}))

    # 5) SIGTERM·Content-Length 방어
    defense = defense_smoke()
    checks.append(("버그5: 1MB 초과 본문 → 413으로 거절하고 서버 생존",
                   defense["status"] == 413 and defense["alive"]))
    sig = sigterm_smoke()
    checks.append(("버그5: SIGTERM에 데드락 없이 종료(5초 이내)", sig["exited"] and sig["seconds"] < 5))

    # 6) 작은 어긋남·데드코드
    full4 = tools.run_all({"text": s4_text, "base_date": BASE})
    reserves = [e for e in full4["events"] if e.get("reserve")]
    checks.append(("버그6: 우천 순연을 '예비일'로 구분",
                   len(reserves) == 1 and reserves[0]["kind_label"] == "예비일" and not reserves[0]["is_deadline"]))
    prep = [it for it in full4["checklist"]["items"] if it["category"] in ("준비물", "복장")]
    checks.append(("버그6: 준비물 기한 = 행사 전날(2026-12-09, 시각 없음)",
                   bool(prep) and all(it["due"] == "2026-12-09" and it["due_time"] is None for it in prep)))
    conf = [it for it in full4["checklist"]["items"] if it["category"] == "확인"]
    checks.append(("버그6: 확인(유의사항) 항목에 관련 행사일 기한 연결",
                   bool(conf) and all(it["due"] for it in conf)))
    kakao_none = tools.call_tool("export_ics_calendar", {"text": s1_text, "base_date": BASE})
    checks.append(("버그6: ics none 응답은 카톡 마지막 줄을 '첨부'로 말하지 않음",
                   "첨부" not in kakao_none["kakao_text"] and 'ics:"compact"' in kakao_none["kakao_text"]))
    checks.append(("버그6: classify_doc_type 반환값 정리(문자열 1개)",
                   isinstance(extract.classify_doc_type(s1_text), str)))

    # 기능1) analyze_notice 원샷
    an = tools.call_tool("analyze_notice", {"text": s1_text, "base_date": BASE})
    checks.append(("기능1: analyze_notice 한 번에 요약·일정·긴급·체크리스트·링크·지문",
                   an["ok"] and an["document"]["summary"] and an["events"] and an["urgent"]
                   and an["todo"] and an["calendar_links"] and an["fingerprint"]))
    full1 = tools.run_all({"text": s1_text, "base_date": BASE})
    urg_all = full1["checklist"].get("urgent") or []
    checks.append(("기능1: D-0~D-3 긴급 항목 4건 분리(s1 전체 체크리스트)",
                   len(urg_all) == 4 and {u["d_day"] for u in urg_all} == {"D-1", "D-3"}))
    checks.append(("기능1: 원샷 응답의 urgent는 D-0~D-3만",
                   bool(an["urgent"]) and {u["d_day"] for u in an["urgent"]} <= {"D-DAY", "D-1", "D-2", "D-3"}))
    checks.append(("기능1: 기본 응답 <= 2,000자", len(json.dumps(an, ensure_ascii=False)) <= SIZE_LIMIT))
    heavy = [f"{sid}{flags}" for sid, fname, _ in SAMPLES for flags in ({}, {"kakao": True}, {"links": False}, {"links": True, "kakao": True})
             for r in [tools.call_tool("analyze_notice", {"text": read(fname), "base_date": BASE, **flags})]
             if not r.get("ok") or len(json.dumps(r, ensure_ascii=False)) > SIZE_LIMIT]
    checks.append(("기능1: 샘플 5종 × 옵션 4종 모두 <= 2,000자", not heavy))
    nl = tools.call_tool("analyze_notice", {"text": s1_text, "base_date": BASE, "links": False, "kakao": True})
    checks.append(("기능1: links:false=링크 없음 · kakao:true=카톡 문구 포함",
                   nl["calendar_links"] == [] and "📌" in nl["kakao_text"]))
    runs = [tools.call_tool("analyze_notice", {"text": s1_text, "base_date": BASE}) for _ in range(5)]
    checks.append(("기능1: analyze_notice 5회 재실행 지문 동일", len({r["fingerprint"] for r in runs}) == 1))

    # 기능2) 상대 날짜
    er = tools.call_tool("extract_deadlines", {"text": REL_TEXT, "base_date": BASE})
    tmrw = find_event(er, "준비물")
    fri = find_event(er, "참가비")
    mon = find_event(er, "운영위원회")
    same_day = find_event(er, "참관")
    today = find_event(er, "회신서")
    checks.append(("기능2: '내일' = 2026-12-02 (D-1)", bool(tmrw) and tmrw["when"].startswith("2026-12-02") and tmrw["d_day"] == "D-1"))
    checks.append(("기능2: '이번 주 금요일' = 2026-12-04 (5,000원 금액 안 죽임)",
                   bool(fri) and fri["when"].startswith("2026-12-04") and fri["label"] == "참가비 5,000원 납부"))
    checks.append(("기능2: '다음 주 월요일' = 2026-12-07 09:30", bool(mon) and mon["when"].startswith("2026-12-07 09:30")))
    checks.append(("기능2: '당일 오전 9시' = 행사일 12/10 09:00", bool(same_day) and same_day["when"].startswith("2026-12-10 09:00")))
    checks.append(("기능2: '오늘 18:00' = 2026-12-01 18:00", bool(today) and today["when"].startswith("2026-12-01 18:00")))
    checks.append(("기능2: '오늘의 날씨' 같은 문장은 일정으로 만들지 않음",
                   not any("날씨" in e["label"] for e in er["events"])))

    # 기능3) 신청 링크·계좌 마스킹
    lp = tools.call_tool("parse_notice", {"text": LINK_TEXT, "base_date": BASE})
    lc = tools.call_tool("build_checklist", {"text": LINK_TEXT, "base_date": BASE})
    acc = (lp["document"].get("accounts") or [None])[0]
    acc_text = acc["masked"] if isinstance(acc, dict) else (acc or "")
    checks.append(("기능3: 구글폼 신청 URL 추출", any("forms.gle" in u for u in lp["document"].get("links", []))))
    checks.append(("기능3: 체크리스트에 신청 링크 연결(apply_links)", any("forms.gle" in (u or "") for u in (lc.get("apply_links") or []))))
    checks.append(("기능3: 계좌는 끝 4자리만(***-***-**9012)",
                   acc_text.endswith("9012") and acc_text.count("*") >= 4))
    payload = json.dumps([lp, lc], ensure_ascii=False)
    checks.append(("기능3: 응답에 원문 계좌번호(123-456-789012) 미노출", "123-456-789012" not in payload))

    # 기능4) diff 장소·유의사항
    new_s4 = s4_text.replace(
        "수원 어린이생태체험관 (집결: 어린이집 앞 주차장 09:10)",
        "수원 자연학습원 (집결: 어린이집 정문 09:20)",
    ).replace("12. 17.(목)로 순연", "12. 18.(금)로 순연")
    dv = tools.call_tool("diff_notices", {"old_text": s4_text, "new_text": new_s4, "base_date": BASE})
    checks.append(("기능4: 장소(행사장) 변경 감지",
                   (dv["venue"]["changed"] or {}).get("after", "").startswith("수원 자연학습원")))
    checks.append(("기능4: 집결 장소 변경도 따로 감지(v1.5 분리 비교)",
                   (dv["gathering"]["changed"] or {}).get("after", "").startswith("어린이집 정문")))
    checks.append(("기능4: 유의사항(우천 순연) 변경 감지",
                   len(dv["cautions"]["changed"]) == 1 and "12. 18." in dv["cautions"]["changed"][0]["after"]))
    checks.append(("기능4: 바뀐 점 4가지(일정·행사장·집결지·유의사항)·요약 포함",
                   dv["change_count"] == 4 and "장소 변경" in dv["summary"] and "집결 장소 변경" in dv["summary"]
                   and "유의사항 변경" in dv["summary"]))
    checks.append(("기능4: diff 응답 <= %d자" % DIFF_SIZE_LIMIT,
                   len(json.dumps(dv, ensure_ascii=False)) <= DIFF_SIZE_LIMIT))

    # 기능5) 긴급(D-0~D-3) 묶음
    bc = tools.call_tool("build_checklist", {"text": s1_text, "base_date": BASE})
    checks.append(("기능5: build_checklist urgent에 D-0~D-3만",
                   bool(bc["urgent"]) and bc["urgent_count"] == len(bc["urgent"])
                   and all(u["d_day"] in ("D-DAY", "D-1", "D-2", "D-3") for u in bc["urgent"])))
    checks.append(("기능5: urgent 항목은 체크리스트 목록에도 그대로 있음",
                   {u["item"] for u in bc["urgent"]} <= {it["item"] for it in bc["items"]}))
    return checks


def _declared_count(resp: dict, cat: str) -> int:
    """응답의 todo·urgent에 적힌 종류별 항목 수('서류 3개: …'는 3으로 센다)."""
    n = 0
    for row in (resp.get("todo") or []) + (resp.get("urgent") or []):
        if row.get("cat") != cat:
            continue
        m = re.match(r"^.+? (\d+)개: ", row.get("item") or "")
        n += int(m.group(1)) if m else 1
    return n


def _schema_texts(schema) -> list[str]:
    out: list[str] = []
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "description" and isinstance(value, str):
                out.append(value)
            elif key in ("properties", "items") or isinstance(value, (dict, list)):
                out.extend(_schema_texts(value))
    elif isinstance(schema, list):
        for value in schema:
            out.extend(_schema_texts(value))
    return out


def v15_checks() -> list[tuple[str, bool]]:
    """v1.5 — 버그·구조 개선 8건 + 신규 기능 2건(merge_notices·행사장/집결지 분리) + 보안 검수 문구."""
    checks: list[tuple[str, bool]] = []
    s1_text = read(SAMPLES[0][1])
    s4_text = read(SAMPLES[3][1])
    s5_text = read(SAMPLES[4][1])

    # 1) analysis 경량 응답 누락 경고
    parsed = tools.call_tool("parse_notice", {"text": s4_text, "base_date": BASE})
    gap = tools.call_tool("build_checklist", {"analysis": parsed, "base_date": BASE})
    full_total = tools.call_tool("build_checklist", {"text": s4_text, "base_date": BASE})["total"]
    gap_warn = " ".join(gap.get("warnings") or [])
    checks.append(("버그1: parse_notice(경량)를 analysis로 넘기면 항목 누락을 경고",
                   "경량 응답" in gap_warn and "text(원문)" in gap_warn))
    checks.append(("버그1: 경고에 원문 기준 개수와 실제 개수를 함께 표시",
                   f"{parsed['stats']['items']}개" in gap_warn and gap["total"] < parsed["stats"]["items"]))
    with_text = tools.call_tool("build_checklist", {"analysis": parsed, "text": s4_text, "base_date": BASE})
    checks.append(("버그1: analysis + text를 함께 주면 전체 항목으로 다시 해석",
                   with_text["total"] == full_total))
    one = tools.call_tool("analyze_notice", {"text": s4_text, "base_date": BASE})
    one_gap = tools.call_tool("build_checklist", {"analysis": one, "base_date": BASE})
    checks.append(("버그1: analyze_notice 결과를 analysis로 넘겨도 누락 경고",
                   "경량 응답" in " ".join(one_gap.get("warnings") or [])))

    # 2) 두 글자 일정명
    two = tools.call_tool("extract_deadlines", {"text": TWO_CHAR_TEXT, "base_date": BASE})
    labels = {e["label"] for e in two.get("events") or []}
    checks.append(("버그2: '12/10 견학' → 일정명 '견학'(윗줄 문장 아님)", "견학" in labels))
    checks.append(("버그2: '12/12 소풍' → 일정명 '소풍'", "소풍" in labels))
    checks.append(("버그2: '12/15 상담' → 일정명 '상담'", "상담" in labels))
    checks.append(("버그2: '12/20 개학' → 일정명 '개학'", "개학" in labels))
    checks.append(("버그2: 두 글자 일정 4건 모두 날짜도 맞음",
                   [(e["label"], e["when"][:10]) for e in two["events"]] == [
                       ("견학", "2026-12-10"), ("소풍", "2026-12-12"),
                       ("상담", "2026-12-15"), ("개학", "2026-12-20")]))

    # 3) 계좌 마스킹 + 전화번호 오인 제외
    masked_analysis = extract.analyze(MASK_TEXT, BASE)
    accounts = masked_analysis["document"]["accounts"]
    acc = accounts[0] if accounts else None
    checks.append(("버그3: 전화번호(031-123-4567)는 계좌로 잡지 않음(계좌 1건만)", len(accounts) == 1))
    checks.append(("버그3: 계좌는 끝 4자리만 남긴 마스킹 값",
                   bool(acc) and acc["masked"] == "***-***-**9012"))
    full_ics = tools.call_tool("export_ics_calendar", {"text": MASK_TEXT, "base_date": BASE, "ics": "full"})
    checks.append(("버그3: ics:full 근거 인용에도 원문 계좌 미노출", "123-456-789012" not in full_ics["ics"]))
    checks.append(("버그3: ics:full 인용에 마스킹 값은 남음",
                   "***-***-**9012" in util.quote("참가비: 10,000원 (○○은행 123-456-789012 예금주 ○○재단)")))
    demo = tools.run_all({"text": MASK_TEXT, "base_date": BASE})
    checks.append(("버그3: /api/analyze(시연 응답)에도 원문 계좌 미노출",
                   "123-456-789012" not in json.dumps(demo, ensure_ascii=False)))
    checks.append(("버그3: 근거 인용의 전화번호는 그대로 유지(마스킹 안 함)",
                   util.quote("납부 문의: 031-123-4567") == "납부 문의: 031-123-4567"))

    # 4) 준비물 한 줄 묶음 → 체크리스트가 2,000자 안에 전부
    coverage_ok, coverage_rows = True, []
    for sid, fname, _label in SAMPLES:
        text = read(fname)
        checklist = tools.call_tool("build_checklist", {"text": text, "base_date": BASE})
        resp = tools.call_tool("analyze_notice", {"text": text, "base_date": BASE})
        for cat, n in checklist["counts"].items():
            if cat == "일정":  # 일정 항목은 events 목록으로 대신 담긴다
                continue
            got = _declared_count(resp, cat)
            coverage_rows.append(f"{sid}:{cat} {got}/{n}")
            if got != n:
                coverage_ok = False
        if resp["counts"]["items"] != checklist["total"]:
            coverage_ok = False
    checks.append(("버그4: 샘플 5종 모두 todo·urgent에 체크리스트가 빠짐없이 담김", coverage_ok))
    an4 = tools.call_tool("analyze_notice", {"text": s4_text, "base_date": BASE})
    supply_row = next((r for r in an4["todo"] if r["cat"] == "준비물"), None)
    checks.append(("버그4: 준비물은 '준비물 N개: …' 한 줄로 묶임",
                   bool(supply_row) and supply_row["item"].startswith("준비물 5개: ")))
    checks.append(("버그4: 같은 종류가 같은 기한이면 서류도 한 줄로 묶임",
                   any(r["cat"] == "서류" and r["item"].startswith("서류 3개: ") for r in an4["todo"])))
    sizes = [len(json.dumps(tools.call_tool("analyze_notice", {"text": read(fname), "base_date": BASE}),
                            ensure_ascii=False)) for _sid, fname, _l in SAMPLES]
    checks.append(("버그4: analyze_notice 기본 응답 5종 모두 2,000자 이내", all(s <= SIZE_LIMIT for s in sizes)))
    checks.append(("버그4: 체크리스트가 잘리지 않음(trimmed여도 todo 종류는 그대로)",
                   {r["cat"] for r in an4["todo"]} >= {"납부", "서류", "준비물", "복장", "확인", "신청"}))

    # 5) 과거 요일 경고
    past = tools.call_tool("extract_deadlines", {"text": PAST_REL_TEXT, "base_date": "2026-12-05"})
    fri = find_event(past, "참가비")
    checks.append(("버그5: 기준일 토요일에 '이번 주 금요일'은 12/04(과거)로 계산",
                   bool(fri) and fri["when"].startswith("2026-12-04") and fri.get("past") is True))
    checks.append(("버그5: 과거로 계산된 상대 날짜에 경고를 남김",
                   any("과거" in w for w in past.get("warnings") or [])))
    future = tools.call_tool("extract_deadlines", {"text": PAST_REL_TEXT, "base_date": BASE})
    checks.append(("버그5: 미래로 계산되는 기준일에는 불필요한 경고 없음",
                   not any("과거" in w for w in future.get("warnings") or [])))

    # 6) 연도 경고 오집계
    yr = tools.call_tool("extract_deadlines", {"text": YEAR_TEXT, "base_date": BASE})
    checks.append(("버그6: 연도가 모두 명시된 문서에는 '연도 표기가 없는' 경고 없음",
                   not any("연도 표기가 없는" in w for w in yr.get("warnings") or [])))
    checks.append(("버그6: 상대 날짜·예비일은 정상 인식(2건 이상)", len(yr["events"]) >= 2))

    # 7) links 필드명 분리
    lc = tools.call_tool("build_checklist", {"text": LINK_TEXT, "base_date": BASE})
    lan = tools.call_tool("analyze_notice", {"text": LINK_TEXT, "base_date": BASE})
    lpn = tools.call_tool("parse_notice", {"text": LINK_TEXT, "base_date": BASE})
    checks.append(("버그7: build_checklist 신청 링크 = apply_links",
                   bool(lc.get("apply_links")) and "links" not in lc))
    checks.append(("버그7: analyze_notice 캘린더 링크 = calendar_links",
                   bool(lan.get("calendar_links")) and "links" not in lan))
    checks.append(("버그7: parse_notice 최상위에 links 없음",
                   "links" not in lpn and bool(lpn["document"].get("links"))))

    # 8) 중복 연산 제거
    orig_export = tools._full_export
    counter = {"n": 0}

    def _spy(*a, **kw):
        counter["n"] += 1
        return orig_export(*a, **kw)

    tools._full_export = _spy
    try:
        light = tools.call_tool("analyze_notice", {"text": s1_text, "base_date": BASE,
                                                  "links": False, "kakao": False})
        calls = counter["n"]
    finally:
        tools._full_export = orig_export
    checks.append(("버그8: links·kakao 모두 false면 ICS/링크 계산을 하지 않음", calls == 0))
    checks.append(("버그8: 그래도 파일 이름은 안내됨", bool(light.get("filename"))))

    # 기능1) merge_notices
    merge_texts = [s1_text, s4_text, s5_text]
    m = tools.call_tool("merge_notices", {"notices": merge_texts, "base_date": BASE})
    checks.append(("기능1: merge_notices 3건 통합 ok", m.get("ok") is True and m["notice_count"] == 3))
    checks.append(("기능1: 문서별 요약 3건",
                   len(m["documents"]) == 3 and [d["doc"] for d in m["documents"]] == [1, 2, 3]))
    whens = [(e["when"][:16], e["doc"]) for e in m["events"]]
    checks.append(("기능1: 일정이 시간순으로 정렬됨", whens == sorted(whens)))
    docs_in_events = {e["doc"] for e in m["events"]}
    checks.append(("기능1: 여러 문서의 일정이 한 목록에 섞임(2개 문서 이상)", len(docs_in_events) >= 2))
    checks.append(("기능1: 긴급 할 일은 D-0~D-3만",
                   bool(m["urgent"]) and all(u["d_day"] in ("D-DAY", "D-1", "D-2", "D-3") for u in m["urgent"])))
    checks.append(("기능1: 문서별 준비물 포함",
                   len(m["supplies"]) >= 2 and all(s.get("items") for s in m["supplies"])))
    checks.append(("기능1: 구글 캘린더 링크 포함",
                   bool(m["calendar_links"]) and m["calendar_links"][0]["url"].startswith("https://calendar.google.com/")))
    checks.append(("기능1: 다음 일정(next) 요약 포함", bool(m.get("next")) and m["next"]["d_day"].startswith("D")))
    checks.append(("기능1: merge 응답 2,000자 이내", len(json.dumps(m, ensure_ascii=False)) <= SIZE_LIMIT))
    combo_sizes = []
    for n in (2, 3, 4, 5):
        texts = [s1_text, s4_text, s5_text, read(SAMPLES[1][1]), read(SAMPLES[2][1])][:n]
        combo_sizes.append(len(json.dumps(
            tools.call_tool("merge_notices", {"notices": texts, "base_date": BASE}), ensure_ascii=False)))
    checks.append((f"기능1: merge_notices 2~5건 모두 2,000자 이내 ({', '.join(f'{n}건 {s:,}자' for n, s in zip((2, 3, 4, 5), combo_sizes))})",
                   all(s <= SIZE_LIMIT for s in combo_sizes)))
    runs = [tools.call_tool("merge_notices", {"notices": merge_texts, "base_date": BASE}) for _ in range(5)]
    checks.append(("기능1: merge_notices 5회 재실행 지문 동일", len({r["fingerprint"] for r in runs}) == 1))
    bad = [tools.call_tool("merge_notices", {"notices": arg, "base_date": BASE})
           for arg in ([s1_text], [s1_text] * 6, "문자열", [s1_text, "짧음"])]
    checks.append(("기능1: 1건·6건·문자열·짧은 원문은 invalid_input으로 거절",
                   all(b.get("ok") is False and b["error"]["code"] == "invalid_input" for b in bad)))

    # 기능2) 행사장·집결지 분리 추출 + diff
    vs = tools.call_tool("parse_notice", {"text": VENUE_SPLIT_TEXT, "base_date": BASE})
    checks.append(("기능2: 행사 장소와 집결 장소를 따로 추출",
                   vs["document"]["venue"] == "수원시청 대강당" and vs["document"]["gathering"] == "수원역 3번 출구"))
    checks.append(("기능2: analyze_notice 응답에도 집결지 포함",
                   tools.call_tool("analyze_notice", {"text": VENUE_SPLIT_TEXT, "base_date": BASE})
                   ["document"]["gathering"] == "수원역 3번 출구"))
    same_line = tools.call_tool("parse_notice", {"text": s4_text, "base_date": BASE})
    checks.append(("기능2: 한 줄 표기 '(집결: …)'도 행사장·집결지로 분리",
                   same_line["document"]["venue"] == "수원 어린이생태체험관"
                   and same_line["document"]["gathering"].startswith("어린이집 앞 주차장")))
    dv2 = tools.call_tool("diff_notices", {"old_text": VENUE_SPLIT_TEXT, "new_text": VENUE_SPLIT_NEW, "base_date": BASE})
    checks.append(("기능2: diff가 행사장 변경을 감지",
                   (dv2["venue"]["changed"] or {}).get("after") == "수원컨벤션센터 컨벤션홀"))
    checks.append(("기능2: diff가 집결지 변경을 따로 감지",
                   (dv2["gathering"]["changed"] or {}).get("after") == "수원역 4번 출구"))
    checks.append(("기능2: diff 요약·건수에 집결지 변경 포함",
                   dv2["change_count"] == 2 and "집결 장소 변경" in dv2["summary"]))

    # 보안 검수: 도구 설명·제목·스키마·INSTRUCTIONS에 명령형·호출 순서 표현 없음
    banned = ("하세요", "하십시오", "하시오", "부르세요", "먼저", "이어서",
              "호출하", "사용하", "권장", "선행", "순서", "우선")
    tool_texts: list[str] = [srv.INSTRUCTIONS]
    for tool in tools.TOOLS:
        tool_texts += [tool["name"], tool["title"], tool["description"]]
        tool_texts += _schema_texts(tool["inputSchema"])
    hits = [t for t in tool_texts for bad_word in banned if bad_word in t]
    checks.append(("보안: 도구 설명·제목·스키마·INSTRUCTIONS에 명령형·호출 순서 표현 없음", not hits))
    checks.append((f"보안: 도구 {EXPECTED_TOOLS}종 이름 확인",
                   [t["name"] for t in tools.TOOLS] == [
                       "analyze_notice", "parse_notice", "extract_deadlines", "build_checklist",
                       "export_ics_calendar", "diff_notices", "merge_notices"]))
    return checks


# --- v1.6 검증용 문서 ----------------------------------------------------
# 4마디 계좌(302-1234-5678-91) — 끝 4자리만 남겨야 한다.
MASK4_TEXT = """[안내] ○○재단 어린이 그림 공모전

접수 기간: 2026. 12. 5.(토) ~ 2026. 12. 20.(일) 18:00
참가비: 10,000원 (○○은행 302-1234-5678-91 예금주 ○○재단)
납부 문의: 031-123-4567
제출서류: 참가 신청서 1부
"""

# 일정 6건 — analyze_notice가 4건만 담고 잘림을 경고해야 한다.
SIX_EVENTS_TEXT = """[안내] ○○초등학교 12월 학사 일정

현장학습: 2026. 12. 8.(화) 09:00
학교운영위원회: 2026. 12. 9.(수) 15:00
제출 기한: 2026. 12. 10.(목) 17:00
스쿨뱅킹 출금: 2026. 12. 11.(금) 10:00
결과 발표: 2026. 12. 15.(화) 18:00
겨울 축제: 2026. 12. 20.(일) 10:00
제출서류: 참가 동의서 1부
"""

# 유의사항 5건(체크리스트는 4건) — 묶음 줄이 '확인 4개: A, B 외 2개'로 줄어야 한다.
LONG_CAUTION_TEXT = """[공모전] ○○시 청년 아이디어 공모전 요강

접수 기간: 2026. 12. 5.(토) ~ 2026. 12. 20.(일) 18:00
제출서류: 신청서 1부, 기획서 1부
유의사항
- 제출서류가 미비하면 접수가 취소될 수 있으니 빠짐없이 준비해 주시기 바랍니다
- 응모작이 다른 공모전 수상작이면 심사에서 제외됩니다
- 허위로 작성된 신청서는 발견 즉시 실격 처리됩니다
- 마감 이후 도착한 작품은 접수가 불가합니다
- 저작권 침해가 확인되면 수상이 취소됩니다
"""

# 준비물 줄이 45자를 넘는 두 문서 — merge_notices가 항목 단위로 자르고 '외 N개'를 붙여야 한다.
SUPPLY_A = """[안내] ○○유치원 봄 현장학습

현장학습: 2026. 12. 10.(목) 09:00
준비물: 도시락통과 물통, 여벌옷 한 벌, 낟잠이불, 개인 우비, 실내화, 손수건, 모자, 선크림
제출서류: 참가 동의서 1부
"""

SUPPLY_B = """[안내] ○○초등학교 운동회

운동회: 2026. 12. 12.(토) 10:00
준비물: 체육복과 운동화, 응원 도구, 돗자리, 물병, 간식, 수건, 모자, 자외선 차단제
제출서류: 참가 신청서 1부
"""

# 반복 일정 — 매주(요일)·매월(일자) 표기만 RRULE로 해석한다.
RECURRENCE_TEXT = """[안내] ○○유치원 12월 방과후 안내

현장학습: 2026. 12. 10.(목) 09:00
매주 화·목 방과후 수업
매주 금요일 도서관 책 반납
매월 15일 스쿨뱅킹 출금
제출서류: 참가 동의서 1부
"""

# 격주 표기
RECUR_BIWEEK_TEXT = """[안내] ○○초등학교 상담 안내

격주 금요일 학부모 상담
제출서류: 상담 신청서 1부
"""


def v16_checks() -> list[tuple[str, bool]]:
    """v1.6 — 백엔드 보완 5건 + 반복 일정(RRULE) + 웹_API 동기화 + 보안 문구."""
    checks: list[tuple[str, bool]] = []
    s1_text = read(SAMPLES[0][1])
    s4_text = read(SAMPLES[3][1])

    # 1) 4마디 계좌 마스킹
    acc = extract.analyze(MASK4_TEXT, BASE)["document"]["accounts"]
    checks.append(("v1.6-1: 4마디 계좌(302-1234-5678-91)도 계좌로 인식", len(acc) == 1))
    checks.append(("v1.6-1: 4마디 계좌는 끝 4자리만 노출(***-****-**78-91)",
                   bool(acc) and acc[0]["masked"] == "***-****-**78-91"))
    quoted = util.quote("입금: ○○은행 302-1234-5678-91 예금주 ○○재단")
    checks.append(("v1.6-1: 근거 인용에서도 4마디 계좌 원문 미노출",
                   "302-1234-5678-91" not in quoted and "***-****-**78-91" in quoted))
    demo4 = tools.run_all({"text": MASK4_TEXT, "base_date": BASE})
    checks.append(("v1.6-1: /api/analyze 응답에도 4마디 계좌 원문 0건",
                   "302-1234-5678-91" not in json.dumps(demo4, ensure_ascii=False)))
    ics4 = tools.call_tool("export_ics_calendar", {"text": MASK4_TEXT, "base_date": BASE, "ics": "full"})
    checks.append(("v1.6-1: ics:full 인용에도 4마디 계좌 원문 0건",
                   "302-1234-5678-91" not in ics4.get("ics", "")))

    # 2) analyze_notice 일정 잘림 경고
    an6 = tools.call_tool("analyze_notice", {"text": SIX_EVENTS_TEXT, "base_date": BASE})
    warn6 = " ".join(an6.get("warnings") or [])
    checks.append(("v1.6-2: 일정 4건 초과 시 '일정 4건만 표시(전체 6건)' 경고",
                   "일정 4건만 표시(전체 6건)" in warn6))
    checks.append(("v1.6-2: 경고와 함께 일정 4건·전체 개수 6건 유지",
                   len(an6["events"]) == 4 and an6["counts"]["events"] == 6))
    an_s4 = tools.call_tool("analyze_notice", {"text": s4_text, "base_date": BASE})
    checks.append(("v1.6-2: 샘플4(일정 5건)에도 잘림 경고",
                   "일정 4건만 표시(전체 5건)" in " ".join(an_s4.get("warnings") or [])))
    an_s1 = tools.call_tool("analyze_notice", {"text": s1_text, "base_date": BASE})
    checks.append(("v1.6-2: 일정 4건 이하 문서에는 잘림 경고 없음",
                   not any("만 표시(전체" in w for w in an_s1.get("warnings") or [])))

    # 2) 유의사항 묶음 '외 N개'
    cc = tools.call_tool("analyze_notice", {"text": LONG_CAUTION_TEXT, "base_date": BASE})
    row = next((r for r in cc.get("todo") or [] if r["cat"] == "확인"), None)
    checks.append(("v1.6-2: 유의사항 묶음이 길면 '확인 4개: A, B 외 2개'로 남은 개수 표시",
                   bool(row) and re.fullmatch(r"확인 4개: .+ 외 \d+개", row["item"]) is not None))
    cautions = extract.analyze(LONG_CAUTION_TEXT, BASE)["cautions"]
    kept = []
    if row and " 외 " in row["item"]:
        kept = [x.strip() for x in row["item"].split(": ", 1)[1].rsplit(" 외 ", 1)[0].split(",")]
    checks.append(("v1.6-2: 묶음에 남은 유의사항은 원문 문장 그대로(중간 잘림 없음)",
                   bool(kept) and all(k in cautions for k in kept)))

    # 3) merge_notices 준비물 항목 단위 자르기
    mg = tools.call_tool("merge_notices", {"notices": [SUPPLY_A, SUPPLY_B], "base_date": BASE})
    long_sup = max(mg["supplies"], key=lambda s: s["count"])
    names = [x.strip() for x in long_sup["items"].rsplit(" 외 ", 1)[0].split(",")]
    checks.append(("v1.6-3: merge 준비물이 글자 중간이 아닌 항목 단위로 잘림('외 N개')",
                   " 외 " in long_sup["items"] and "…" not in long_sup["items"]))
    checks.append(("v1.6-3: 잘린 묶음의 남은 항목은 원문 이름 그대로",
                   bool(names) and all(n in (SUPPLY_A + SUPPLY_B) for n in names)))
    checks.append(("v1.6-3: 준비물 전체 개수는 count로 유지",
                   long_sup["count"] >= len(names) and long_sup["count"] == 8))

    # 4) RRULE
    ex = tools.call_tool("extract_deadlines", {"text": RECURRENCE_TEXT, "base_date": BASE})
    by = {e["label"]: e for e in ex["events"]}
    cls = by.get("방과후 수업")
    lib = by.get("도서관 책 반납")
    pay = by.get("스쿨뱅킹 출금")
    checks.append(("v1.6-4: '매주 화·목' → FREQ=WEEKLY;BYDAY=TU,TH (첫 발생 12/01 화)",
                   bool(cls) and cls.get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH" and cls["when"].startswith("2026-12-01")))
    checks.append(("v1.6-4: '매주 금요일' → FREQ=WEEKLY;BYDAY=FR (첫 발생 12/04 금)",
                   bool(lib) and lib.get("rrule") == "FREQ=WEEKLY;BYDAY=FR" and lib["when"].startswith("2026-12-04")))
    checks.append(("v1.6-4: '매월 15일' → FREQ=MONTHLY;BYMONTHDAY=15 (12/15)",
                   bool(pay) and pay.get("rrule") == "FREQ=MONTHLY;BYMONTHDAY=15" and pay["when"].startswith("2026-12-15")))
    checks.append(("v1.6-4: 반복 일정 사람용 표기(repeat) 함께 반환",
                   bool(cls) and cls.get("repeat") == "매주 화·목" and pay.get("repeat") == "매월 15일"))
    checks.append(("v1.6-4: 날짜가 적힌 일정에는 RRULE을 붙이지 않음",
                   "rrule" not in (by.get("현장학습") or {})))
    bi = tools.call_tool("extract_deadlines", {"text": RECUR_BIWEEK_TEXT, "base_date": BASE})
    bi_ev = next((e for e in bi["events"] if "상담" in e["label"]), None)
    checks.append(("v1.6-4: '격주 금요일' → FREQ=WEEKLY;INTERVAL=2;BYDAY=FR",
                   bool(bi_ev) and bi_ev.get("rrule") == "FREQ=WEEKLY;INTERVAL=2;BYDAY=FR"))

    ics = tools.call_tool("export_ics_calendar", {"text": RECURRENCE_TEXT, "base_date": BASE, "ics": "compact"})
    raw_ics = ics.get("ics", "")
    rrule_lines = [l for l in raw_ics.split("\r\n") if l.startswith("RRULE:")]
    checks.append(("v1.6-4: ICS에 RRULE 3줄(세미콜론·쉼표 그대로)",
                   rrule_lines == ["RRULE:FREQ=WEEKLY;BYDAY=TU,TH", "RRULE:FREQ=WEEKLY;BYDAY=FR",
                                   "RRULE:FREQ=MONTHLY;BYMONTHDAY=15"]))
    checks.append(("v1.6-4: 카톡 요약에도 반복 주기 표기",
                   "(매주 화·목)" in ics.get("kakao_text", "") and "(매월 15일)" in ics.get("kakao_text", "")))
    full_rec = tools.run_all({"text": RECURRENCE_TEXT, "base_date": BASE})
    from chaenggim import render as render_mod  # 지역 import(테스트 전용)
    md = render_mod.reply_markdown(full_rec)
    checks.append(("v1.6-4: 마크다운 답변에도 반복 주기 표기", "매주 화·목" in md))
    an_rec = tools.call_tool("analyze_notice", {"text": RECURRENCE_TEXT, "base_date": BASE})
    rec_rows = {e["label"]: e for e in an_rec["events"]}
    checks.append(("v1.6-4: analyze_notice 일정에 rrule·repeat 포함",
                   (rec_rows.get("방과후 수업") or {}).get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH"
                   and (rec_rows.get("방과후 수업") or {}).get("repeat") == "매주 화·목"))
    reused = tools.call_tool("extract_deadlines", {
        "analysis": tools.call_tool("parse_notice", {"text": RECURRENCE_TEXT, "base_date": BASE}),
        "base_date": BASE})
    re_row = next((e for e in reused["events"] if e["label"] == "방과후 수업"), None)
    checks.append(("v1.6-4: analysis로 이어받아도 rrule 유지", bool(re_row) and re_row.get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH"))
    fp_hits = [sid for sid, fname, _l in SAMPLES
               for e in tools.run_all({"text": read(fname), "base_date": BASE})["events"] if e.get("rrule")]
    checks.append(("v1.6-4: 샘플 s1~s5 오탑 0건(반복 표기 없는 문서)", not fp_hits))

    # 5) /api/diff · /api/merge · chunked 요청
    api = api_v16_smoke()
    checks.append(("v1.6-5: POST /api/diff → ok·바뀐 점 8가지",
                   api["diff_ok"] and api["diff_count"] == 8))
    checks.append(("v1.6-5: POST /api/merge → ok·문서 2건 통합",
                   api["merge_ok"] and api["merge_docs"] == 2))
    checks.append(("v1.6-5: Transfer-Encoding: chunked 요청 본문도 처리(도구 7종)",
                   api["chunk_status"] == 200 and api["chunk_tools"] == EXPECTED_TOOLS))
    checks.append(("v1.6-5: 정적 화면에 3개 탭·urgent·gathering·apply_links·accounts·rrule 표시",
                   api["ui_ok"]))

    # 6) 개인정보·보안 문구·버전
    needles = ("홍길동", "테스트직업", "테스트기관", "010-0000-0000", "test-user")
    haystack = ""
    for root, _dirs, files in os.walk(os.path.join(HERE, "chaenggim")):
        for name in files:
            if name.endswith((".py", ".html")):
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    haystack += f.read()
    for sid, fname, _l in SAMPLES:
        haystack += read(fname)
    checks.append(("v1.6-6: 코드·샘플·화면에 개인정보 0건", not any(n in haystack for n in needles)))

    banned = ("하세요", "하십시오", "하시오", "부르세요", "먼저", "이어서",
              "호출하", "사용하", "권장", "선행", "순서", "우선")
    texts = [srv.INSTRUCTIONS]
    for tool in tools.TOOLS:
        texts += [tool["name"], tool["title"], tool["description"]] + _schema_texts(tool["inputSchema"])
    checks.append(("v1.6-6: 도구 설명·스키마·INSTRUCTIONS에 명령형·호출 순서 표현 0건",
                   not any(b in t for t in texts for b in banned)))
    checks.append(("v1.6-6: __version__ 값이 버전 형식(예: 1.7.0)",
                   re.fullmatch(r"\d+\.\d+\.\d+", __version__) is not None))
    return checks


def api_v16_smoke() -> dict:
    """웹 시연용 API(/api/diff·/api/merge)와 chunked 본문 처리."""
    import socket

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    out = {"diff_ok": False, "diff_count": 0, "merge_ok": False, "merge_docs": 0,
           "chunk_status": 0, "chunk_tools": 0, "ui_ok": False}
    s4_text = read(SAMPLES[3][1])
    revised = s4_text
    for before, after in agent.REVISED_EDITS:
        revised = revised.replace(before, after)
    try:
        def _post(path, body):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)

        diff = _post("/api/diff", {"old_text": s4_text, "new_text": revised, "base_date": BASE})
        out["diff_ok"] = bool(diff.get("ok"))
        out["diff_count"] = diff.get("change_count", 0)
        merge = _post("/api/merge", {"notices": [s4_text, read(SAMPLES[4][1])], "base_date": BASE})
        out["merge_ok"] = bool(merge.get("ok"))
        out["merge_docs"] = merge.get("notice_count", 0)

        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}).encode("utf-8")
        halves = [body[:len(body) // 2], body[len(body) // 2:]]
        chunked = b"".join(f"{len(c):X}\r\n".encode() + c + b"\r\n" for c in halves) + b"0\r\n\r\n"
        sock = socket.create_connection(("127.0.0.1", port), timeout=15)
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            b"Accept: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" + chunked
        )
        data = b""
        while True:
            part = sock.recv(65536)
            if not part:
                break
            data += part
        sock.close()
        head, _, rest = data.partition(b"\r\n\r\n")
        out["chunk_status"] = int(head.split(b" ")[1]) if head.startswith(b"HTTP/") else 0
        try:
            out["chunk_tools"] = len(json.loads(rest.decode("utf-8")).get("result", {}).get("tools", []))
        except (UnicodeDecodeError, json.JSONDecodeError):
            out["chunk_tools"] = 0

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as r:
            html = r.read().decode("utf-8")
        out["ui_ok"] = all(k in html for k in (
            "단건 정리", "안내문 비교", "여러 안내문 통합", "urgent", "gathering",
            "apply_links", "accounts", "rrule", "/api/diff", "/api/merge"))
    finally:
        httpd.shutdown()
        httpd.server_close()
    return out


# --- v1.7 검증용 문서 ----------------------------------------------------
# 기간 있는 반복: "25일 연속 종일 일정"이 아니라 기간 시작일의 해당 요일부터 종료일(UNTIL)까지.
RECUR_PERIOD_TEXT = """[안내] ○○초등학교 겨울방학 방과후학교 안내

매주 화·목 방과후 수업 14:00 (12/29~1/22)
참가 신청: 12/8 10:00까지 담임 선생님께 제출
제출서류: 참가 신청서 1부
"""

# 풀어 쓴 요일 표기('화요일·목요일', '월요일, 수요일') + 일요일 오인 확인
RECUR_SPELLED_TEXT = """[안내] ○○초등학교 돌봄교실 안내

매주 화요일·목요일 돌봄교실 15:00
매주 월요일, 수요일 방과후 영어 16:00
매주 일요일 가족봉사 10:00
제출서류: 참가 신청서 1부
"""

# 부정·안내성 문구('급식 없음'·'휴무'·'미운영')는 반복 일정에서 제외
RECUR_NEGATIVE_TEXT = """[안내] ○○초등학교 12월 급식 안내

※ 매주 수요일 급식 없음
매주 금요일 휴무
매주 화요일 미운영
매주 월요일 학부모 상담 15:00
제출서류: 참가 신청서 1부
"""

# 반복 요일만 바뀐 경우 — 단순 날짜 변경이 아니라 '반복 요일 변경'으로 표시되어야 한다.
RECUR_DIFF_OLD = """[안내] ○○초등학교 방과후학교 안내

매주 화 방과후 수업 14:00 (12/29~1/22)
제출서류: 참가 신청서 1부
"""

RECUR_DIFF_NEW = RECUR_DIFF_OLD.replace("매주 화 ", "매주 목 ")
RECUR_DIFF_UNTIL = RECUR_DIFF_OLD.replace("1/22", "2/5")

# --- v1.8 검증용 문서 ----------------------------------------------------
# 1) 아침 시간 지정 반복 — UNTIL을 KST 23:59:59(=UTC 14:59:59)로 적어 종료일 다음 날(1/23 08:00)이 생기지 않게.
RECUR_MORNING_TEXT = """[안내] ○○유치원 주말 수영 안내

매주 금·토 오전 8시 (12/4~1/22) 수영 교실
제출서류: 참가 신청서 1부
"""

# 2) '매주' 앞쪽 일정 이름 — 윗줄 제목('겨울방학 안내')으로 대체되지 않는다.
RECUR_LABEL_BEFORE_TEXT = """[안내] ○○초등학교 겨울방학 안내

방과후 수업 매주 화·목 14:00 (12/29~1/22)
제출서류: 참가 신청서 1부
"""
RECUR_LABEL_DATES_FIRST_TEXT = """[안내] ○○초등학교 겨울방학 안내

12/29부터 1/22까지 매주 화·목 14:00 방과후 수업
제출서류: 참가 신청서 1부
"""

# 3) 종료일만 적힌 반복 — 기준일 이후 첫 해당 요일부터 2027-01-22까지, 14:00 유지.
RECUR_UNTIL_ONLY_TEXT = """[안내] ○○초등학교 방과후 안내

방과후 수업: 매주 화·목 14:00, 2027년 1월 22일까지
제출서류: 참가 신청서 1부
"""

# 4) 괄호 안 '없음'은 무시하고, 괄호 밖 '휴무' 줄만 반복 일정에서 뺀다.
RECUR_PAREN_TEXT = """[안내] ○○초등학교 체육 안내

매주 수요일 체육 수업 (별도 준비물 없음)
매주 금요일 휴무
제출서류: 신청서 1부
"""

# 5) 종일 반복 — DTSTART가 DATE이므로 UNTIL도 DATE(YYYYMMDD) 형식.
RECUR_ALLDAY_TEXT = """[안내] ○○초등학교 겨울방학 안내

매주 금 겨울방학 특강 (12/4~1/22)
제출서류: 참가 신청서 1부
"""


# --- v1.9 검증용 문서 ----------------------------------------------------
# 1) 한 줄로 붙여 들어온 안내문 — 반복 + 한 줄 준비물 + 문장형 참가신청 마감.
ONE_LINE_TEXT = (
    "[겨울방학 방과후 안내] 방과후 수업 매주 화·목 14:00 (12/29~1/22), "
    "준비물: 실내화, 필기도구. 참가신청은 12월 10일까지."
)

# 2) 한 줄에 여러 문장·여러 종류가 이어지는 문서 — 준비물·서류·신청 마감을 각각.
SENTENCE_MULTI_TEXT = (
    "[안내] 방과후 수업 매주 화·목 14:00 (12/29~1/22). "
    "준비물: 실내화, 필기도구. 제출서류: 참가 동의서 1부. 신청 마감: 12/10 18:00."
)

# 3) 반복 줄 뒤 문장에 날짜 없이 비용만 적힌 문서 — 없는 일정을 만들지 않아야 한다.
ONE_LINE_NO_DATE_TEXT = "[안내] 방과후 수업 매주 화·목 14:00 (12/29~1/22). 수업료는 3만원입니다."

# 4) 격주 반복에 기간(종료일)이 적힌 문서 — 마지막 회차는 격주 간격을 따라야 한다.
BIWEEK_PERIOD_TEXT = "[안내] 격주 금요일 학부모 상담 (12/4~1/29)"

# 5) '~까지 신청'처럼 행동이 날짜 뒤에 오는 문장형 마감.
TAIL_ACTION_TEXT = """[안내] ○○초등학교 겨울방학 봉사활동

봉사활동은 12월 10일까지 신청하세요.
준비물: 실내화
"""


# --- v1.10 검증용 문서 ----------------------------------------------------
# 1) 제목만 있는 안내문 — 라벨이 '신청 마감'뿐인 줄에 제목 문맥을 붙여 대상을 밝힌다.
DEADLINE_TITLE_TEXT = """[학부모 상담 안내]

상담 희망 시간을 아래 기한까지 알려 주세요.
신청 마감: 12/2 17:00
"""

# 2) 소제목이 있는 안내문 — 바로 윗 소제목의 대상을 살린다(제목보다 가까운 문맥).
DEADLINE_SUBHEAD_TEXT = """[알림] 12월 안내

방과후 특강 신청

특강 신청서를 아래 기한까지 제출해 주세요.
신청 마감: 12/4 18:00
"""

# 3) 붙일 문맥이 없는 문서 — 이름은 '신청 마감' 그대로, 체크리스트는 '신청 마감 확인'.
DEADLINE_NO_CONTEXT_TEXT = """안내드립니다. 아래 일정을 확인해 주세요.
신청 마감: 12/2 17:00
"""

# 4) 이미 대상이 들어간 이름 — 문맥을 더 붙이지 않는다.
DEADLINE_NAMED_TEXT = """[안내] 방과후 강좌

수강 신청 마감: 12/10 18:00
"""


# --- v1.11 검증용 문서 ----------------------------------------------------
# 1) 글머리표 목록 아래에 마감만 적힌 줄 — 목록 항목('물통')이 아니라 문서 제목이 문맥이다.
BULLET_CONTEXT_TEXT = """[겨울방학 방과후 안내]

준비물
- 실내화
- 물통
신청 마감: 12/10
"""

# 2) '마감'이 다른 단어 안에 든 신청 일정 — 체크리스트가 '마감 확인'을 잃지 않아야 한다.
DEADLINE_WORD_TEXT = """[학급 안내] 교실 환경 개선

교실 바닥 마감재 교체 신청: 12/10 18:00
"""

# 3) 한 줄 안내문 — 앞문장의 일정 이름을 뒷문장 '신청 마감'의 문맥으로 쓴다.
SAME_LINE_CONTEXT_TEXT = "학부모 상담 격주 목요일 15:00 (12/3~1/28). 신청 마감: 12/2 17:00"

# 4) 마감 한 줄만 적힌 안내문 — 짧아도 일정 1건으로 해석한다.
SINGLE_LINE_TEXT = "신청 마감: 12/2 17:00"


# --- v1.12 검증용 문서 ----------------------------------------------------
# 1) 같은 줄 앞문장이 서술 문장 — 문장 통째가 아니라 대상('겨울방학 독서교실')만 문맥으로 쓴다.
PRIOR_STATEMENT_TEXT = "겨울방학 독서교실을 운영합니다. 신청 마감: 12/10"
# 1) 같은 줄 앞문장이 라벨 목록 — 준비물 문장은 문맥이 아니다(이름은 '신청 마감' 그대로).
PRIOR_LABEL_LIST_TEXT = "준비물: 실내화, 물통. 신청 마감: 12/10"
# 1) 대상이 분명하지 않은 설명 문장 — 억지로 문맥을 만들지 않는다.
PRIOR_EXPLAIN_TEXT = "상담은 희망자에 한해 진행합니다. 신청 마감: 12/9"
# 1) 앞문장 + 대상이 든 라벨 — 날짜 바로 앞 문장만 이름으로 쓴다.
PRIOR_PLAIN_LABEL_TEXT = "겨울방학 독서교실을 운영합니다. 참가 신청: 12/10"
# 1) 반복 줄 + 준비물 문장 + 마감 — 준비물 문장을 건너뛰고 반복 일정 이름을 문맥으로 쓴다.
PRIOR_REC_SKIP_TEXT = "학부모 상담 격주 목요일 15:00 (12/3~1/28). 준비물: 앞치마. 신청 마감: 12/2 17:00"
# 1) 숫자 뒤 마침표(날짜 표기)는 문장 끝으로 보지 않는다.
DOTTED_DATE_TEXT = "현장학습 안내. 현장학습 일시: 2026. 12. 10.(목) 09:00"

# 2) 쉼표로 나열한 목록 줄 아래의 마감 — 목록이 아니라 제목이 문맥이다.
COMMA_LIST_CONTEXT_TEXT = """[겨울 캠프 안내]
실내화, 물통, 세면도구
신청 마감: 12/10
"""
# 3) '※' 참고 줄 아래의 마감 — 참고 문구가 아니라 제목이 문맥이다.
NOTE_LINE_CONTEXT_TEXT = """[겨울 캠프 안내]
※ 우천 시 연기
신청 마감: 12/10
"""
# 4) '○○초등학교 학부모 상담' — '○○'는 글머리표가 아니라 기관 자리표시자다.
ORG_PLACEHOLDER_TEXT = """○○초등학교 학부모 상담
신청 마감: 12/9
"""
# 4) '○ 물통'처럼 띄어 쓴 동그라미는 여전히 글머리표 목록이다.
CIRCLE_BULLET_TEXT = """[겨울 캠프 안내]
○ 실내화
○ 물통
신청 마감: 12/10
"""
# 5) 시각 뒤 마침표('15:00.')에서 문장을 끊는다 — 앞 일정 시각이 마감 시각으로 새지 않는다.
TIME_SENT_END_TEXT = "학부모 상담 12/3 15:00. 신청 마감: 12/2 17:00"
# 5) 시각 뒤 마침표 뒤 문장은 마감 라벨만 적힌 문장이다.
TIME_SENT_END_MEETING_TEXT = "설명회 12/5 10:00. 참석 신청 마감"
# 5) 날짜 표기('2026. 12. 1.')의 마침표는 여전히 문장 끝이 아니다.
DOTTED_DATE_SENT_TEXT = "접수 결과는 2026. 12. 1. 발표합니다. 신청 마감: 12/10"


def _weekday_dates(start: str, end: str, weekdays: tuple[int, ...]) -> list[str]:
    """순수 달력 계산으로 해당 기간의 요일별 날짜를 센다(RRULE 전개 결과와 대조하기 위한 기준값)."""
    lo, hi = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    out = []
    day = lo
    while day <= hi:
        if day.weekday() in weekdays:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


def _expand_rrule(rrule_text: str, first: str, time_str: str | None) -> list[dt.datetime]:
    """RRULE을 실제 발생일까지 전개한다(python-dateutil).

    ICS와 같은 기준을 쓴다: 시간 지정 일정은 Asia/Seoul 현지 시각, 종일 일정은 날짜(자정).
    """
    from itertools import islice
    from zoneinfo import ZoneInfo

    from dateutil.rrule import rrulestr  # 검증 환경 의존성(python-dateutil)

    if time_str:
        start_dt = dt.datetime.fromisoformat(first + "T" + time_str).replace(
            tzinfo=ZoneInfo("Asia/Seoul")
        )
    else:
        start_dt = dt.datetime.fromisoformat(first)
    rule = rrulestr(rrule_text, dtstart=start_dt)
    return list(islice(rule, 400))


def v17_checks() -> list[tuple[str, bool]]:
    """v1.7 — 기간 있는 반복·풀어 쓴 요일·부정 문구 제외·diff 요일 변경 + 리뷰 디테일 3건."""
    checks: list[tuple[str, bool]] = []
    s1_text = read(SAMPLES[0][1])

    # 1) 기간 있는 반복 → 첫 해당 요일 + 시간 + UNTIL
    ex = tools.call_tool("extract_deadlines", {"text": RECUR_PERIOD_TEXT, "base_date": BASE})
    ev = find_event(ex, "방과후 수업")
    checks.append(("v1.7-1: 기간 있는 반복이 종일 일정이 아니라 '12/29 14:00' 한 건",
                   bool(ev) and ev["when"].startswith("2026-12-29 14:00")))
    checks.append(("v1.7-1: 기간 시작일(12/29 화)이 첫 발생일",
                   bool(ev) and ev["when"][:10] == "2026-12-29" and ev.get("d_day") == "D-28"))
    checks.append(("v1.7-1: RRULE에 UNTIL=20270122T145959Z (v1.8에서 UTC 시각 교정)",
                   bool(ev) and ev.get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z"))
    checks.append(("v1.7-1: 종일 일정이 아님(all_day false)", bool(ev) and "14:00" in ev["when"] and not ev["when"].endswith("00:00")))
    checks.append(("v1.7-1: 일정 제목이 '14:00 ('로 깨지지 않음", bool(ev) and ev["label"] == "방과후 수업"))
    checks.append(("v1.7-1: 반복 표기에 종료일(until) 포함",
                   bool(ev) and ev.get("repeat") == "매주 화·목" and ev.get("until") == "2027-01-22"))
    checks.append(("v1.7-1: 기간 있는 반복에는 '끝나는 날이 없어' 경고 없음",
                   not any("끝나는 날이 없어" in w for w in ex.get("warnings") or [])))

    ics = tools.call_tool("export_ics_calendar", {"text": RECUR_PERIOD_TEXT, "base_date": BASE, "ics": "compact"})
    span = ics_span(ics, "방과후 수업")
    checks.append(("v1.7-1: ICS가 25일 연속(DTEND 20270123)이 아니라 12/29 하루",
                   span == ("20261229T140000", "20261229T150000")))
    rrule_lines = [l for l in ics["ics"].replace("\r\n ", "").split("\r\n") if l.startswith("RRULE:")]
    checks.append(("v1.7-1: ICS RRULE 한 줄(UNTIL=20270122T145959Z 포함)",
                   rrule_lines == ["RRULE:FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z"]))
    glink = next((u for u in (ics.get("google_links") or [])
                  if u.endswith("&recur=RRULE:FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z")), None)
    checks.append(("v1.7-1: 구글 캘린더 링크에 recur=RRULE(UNTIL 포함)", glink is not None))
    plain = tools.call_tool("export_ics_calendar", {"text": s1_text, "base_date": BASE})
    checks.append(("v1.7-1: 반복이 없는 일정 링크에는 recur를 붙이지 않음",
                   all("recur=" not in u for u in plain["google_links"])))
    an = tools.call_tool("analyze_notice", {"text": RECUR_PERIOD_TEXT, "base_date": BASE})
    arow = find_event(an, "방과후 수업")
    checks.append(("v1.7-1: analyze_notice 일정에도 rrule·repeat·until",
                   bool(arow) and arow.get("rrule", "").endswith("UNTIL=20270122T145959Z")
                   and arow.get("repeat") == "매주 화·목" and arow.get("until") == "2027-01-22"))
    re_use = tools.call_tool("extract_deadlines", {
        "analysis": tools.call_tool("parse_notice", {"text": RECUR_PERIOD_TEXT, "base_date": BASE}),
        "base_date": BASE})
    rrow = next((e for e in re_use["events"] if e["label"] == "방과후 수업"), None)
    checks.append(("v1.7-1: analysis로 이어받아도 UNTIL·until 유지",
                   bool(rrow) and rrow.get("rrule", "").endswith("UNTIL=20270122T145959Z")
                   and rrow.get("until") == "2027-01-22"))

    # 2) 종료일 없는 반복 경고
    no_end = tools.call_tool("extract_deadlines", {"text": RECURRENCE_TEXT, "base_date": BASE})
    warns = " ".join(no_end.get("warnings") or [])
    checks.append(("v1.7-2: 종료일 없는 반복에 '끝나는 날이 없어 계속 반복됩니다' 경고",
                   "끝나는 날이 없어 계속 반복됩니다" in warns))
    checks.append(("v1.7-2: 경고가 어떤 반복인지 일정 이름을 밝힘",
                   any("도서관 책 반납" in w and "끝나는 날이 없어" in w for w in no_end["warnings"])))

    # 3) 풀어 쓴 요일 표기
    sp = tools.call_tool("extract_deadlines", {"text": RECUR_SPELLED_TEXT, "base_date": BASE})
    by = {e["label"]: e for e in sp["events"]}
    checks.append(("v1.7-3: '매주 화요일·목요일' → BYDAY=TU,TH",
                   (by.get("돌봄교실") or {}).get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH"))
    checks.append(("v1.7-3: '매주 월요일, 수요일' → BYDAY=MO,WE",
                   (by.get("방과후 영어") or {}).get("rrule") == "FREQ=WEEKLY;BYDAY=MO,WE"))
    checks.append(("v1.7-3: '요일'의 '일'을 일요일로 잘못 세지 않음(매주 일요일만 SU)",
                   (by.get("가족봉사") or {}).get("rrule") == "FREQ=WEEKLY;BYDAY=SU"))
    checks.append(("v1.7-3: 풀어 쓴 요일 일정 3건 모두 인식", len(sp["events"]) == 3))

    # 4) 격주 경고
    bi = tools.call_tool("extract_deadlines", {"text": RECUR_BIWEEK_TEXT, "base_date": BASE})
    checks.append(("v1.7-4: 격주 반복에 첫 주 확인 경고",
                   any("격주 첫 회 날짜는 기준일 기준으로 잡았으니 첫 주 여부를 확인하세요" in w
                       for w in bi.get("warnings") or [])))

    # 5) 부정·안내성 문구 제외
    neg = tools.call_tool("extract_deadlines", {"text": RECUR_NEGATIVE_TEXT, "base_date": BASE})
    rec_labels = [e["label"] for e in neg["events"] if e.get("rrule")]
    checks.append(("v1.7-5: '급식 없음'·'휴무'·'미운영' 줄은 반복 일정에서 제외",
                   rec_labels == ["학부모 상담"]))
    checks.append(("v1.7-5: 남은 반복 일정은 그대로(매주 월요일 → BYDAY=MO)",
                   (neg["events"][0] if neg["events"] else {}).get("rrule") == "FREQ=WEEKLY;BYDAY=MO"))

    # 6) diff 반복 요일 변경 구분
    d = tools.call_tool("diff_notices", {"old_text": RECUR_DIFF_OLD, "new_text": RECUR_DIFF_NEW, "base_date": BASE})
    changed = next((c for c in d["events"]["changed"] if c["label"] == "방과후 수업"), None)
    ctext = " ".join(changed["changes"]) if changed else ""
    checks.append(("v1.7-6: '매주 화'→'매주 목'을 반복 요일 변경으로 표시", "반복 요일 변경" in ctext))
    checks.append(("v1.7-6: 반복 요일 변경은 단순 날짜 변경으로 표시하지 않음",
                   "날짜 2026-12-01" not in ctext))
    checks.append(("v1.7-6: 바뀐 점은 1가지로 집계", d["change_count"] == 1 and "반복 요일 변경" in d["summary"]))
    d2 = tools.call_tool("diff_notices", {"old_text": RECUR_DIFF_OLD, "new_text": RECUR_DIFF_UNTIL, "base_date": BASE})
    c2 = " ".join((d2["events"]["changed"] or [{}])[0].get("changes") or [])
    checks.append(("v1.7-6: 반복 종료일(UNTIL) 변경도 따로 표시",
                   "반복 종료일 2027-01-22 → 2027-02-05" in c2))

    # 7) 분석 응답 길이(샘플 s5 여유)
    sizes = {sid: len(json.dumps(tools.call_tool("analyze_notice", {"text": read(fname), "base_date": BASE}),
                                  ensure_ascii=False))
             for sid, fname, _l in SAMPLES}
    checks.append((f"v1.7-7: analyze_notice 전 샘플 2,000자 이하 (s5 {sizes['s5']:,}자)",
                   all(v <= SIZE_LIMIT for v in sizes.values())))
    checks.append(("v1.7-7: 샘플 s5는 1,990자 이하로 여유", sizes["s5"] <= 1990))

    # 8) 웹 화면·샘플 API 디테일
    with open(os.path.join(HERE, "chaenggim", "static", "index.html"), encoding="utf-8") as f:
        html = f.read()
    checks.append(("v1.7-8: renderMerge 연도 치환이 /20\\d{2}-/g (모든 연도)", "/20\\d{2}-/g" in html))
    checks.append(("v1.7-8: 미사용 listLines() 함수 제거", "listLines" not in html))
    body1, label1, applied1 = agent.load_sample("1", revised=True)
    body4, label4, applied4 = agent.load_sample("4", revised=True)
    original4 = read(SAMPLES[3][1])
    checks.append(("v1.7-8: 수정본이 없는 샘플1은 revised=1이어도 '수정본' 라벨을 붙이지 않음",
                   applied1 is False and "수정본" not in label1 and body1 == read(SAMPLES[0][1])))
    checks.append(("v1.7-8: 수정본이 있는 샘플4만 '수정본' 라벨·적용 표시",
                   applied4 is True and label4.endswith(" 수정본") and body4 != original4))
    api = api_v17_smoke()
    checks.append(("v1.7-8: /api/sample?n=1&revised=1 → revised false(라벨 그대로)",
                   api["sample1_revised"] is False and "수정본" not in api["sample1_label"]))
    checks.append(("v1.7-8: /api/sample?n=4&revised=1 → revised true", api["sample4_revised"] is True))
    checks.append(("v1.7-8: 청크 끝 개행 LF만 써도 chunked 요청 처리(도구 7종)",
                   api["lf_status"] == 200 and api["lf_tools"] == EXPECTED_TOOLS))

    # 9) 보안·개인정보·버전
    banned = ("하세요", "하십시오", "하시오", "부르세요", "먼저", "이어서",
              "호출하", "사용하", "권장", "선행", "순서", "우선")
    texts = [srv.INSTRUCTIONS]
    for tool in tools.TOOLS:
        texts += [tool["name"], tool["title"], tool["description"]] + _schema_texts(tool["inputSchema"])
    checks.append(("v1.7-9: 도구 설명·스키마·INSTRUCTIONS에 명령형·호출 순서 표현 0건",
                   not any(b in t for t in texts for b in banned)))
    checks.append(("v1.7-9: INSTRUCTIONS에 recur·UNTIL 동작 서술 포함",
                   "recur=RRULE" in srv.INSTRUCTIONS and "UNTIL" in srv.INSTRUCTIONS))
    needles = ("홍길동", "테스트직업", "테스트기관", "010-0000-0000", "test-user")
    haystack = ""
    for root, _dirs, files in os.walk(os.path.join(HERE, "chaenggim")):
        for name in files:
            if name.endswith((".py", ".html")):
                with open(os.path.join(root, name), encoding="utf-8") as f:
                    haystack += f.read()
    for sid, fname, _l in SAMPLES:
        haystack += read(fname)
    # v1.7에서 추가한 테스트용 문서(새 문서에 우연히 개인정보가 섞이지 않았는지)
    haystack += RECUR_PERIOD_TEXT + RECUR_SPELLED_TEXT + RECUR_NEGATIVE_TEXT + RECUR_DIFF_OLD
    checks.append(("v1.7-9: 코드·화면·샘플·테스트 문서에 개인정보 0건", not any(n in haystack for n in needles)))
    return checks


def v18_checks() -> list[tuple[str, bool]]:
    """v1.8 — UNTIL 형식(UTC·DATE)·'매주' 앞 이름·'~까지' 반복·괄호 안 '없음' 무시."""
    checks: list[tuple[str, bool]] = []

    # 0) RRULE 전개 검증 도구(python-dateutil)
    try:
        _expand_rrule("FREQ=WEEKLY;BYDAY=FR;UNTIL=20270122T145959Z", "2026-12-04", "08:00")
        dateutil_ok = True
    except Exception:  # noqa: BLE001 - 도구가 없으면 아래 항목이 의미 없다
        dateutil_ok = False
    checks.append(("v1.8-0: RRULE 전개 검증 도구(python-dateutil) 사용 가능", dateutil_ok))
    if not dateutil_ok:
        return checks

    # 1) 시간 지정 반복의 UNTIL — 한국시각 23:59:59를 UTC(14:59:59Z)로 적는다
    ex = tools.call_tool("extract_deadlines", {"text": RECUR_MORNING_TEXT, "base_date": BASE})
    ev = find_event(ex, "수영")
    checks.append(("v1.8-1: 일정 이름이 '오전 8시'가 아니라 '수영 교실'",
                   bool(ev) and ev["label"] == "수영 교실"))
    checks.append(("v1.8-1: RRULE UNTIL=20270122T145959Z(KST 23:59:59 = UTC 14:59:59)",
                   bool(ev) and ev.get("rrule") == "FREQ=WEEKLY;BYDAY=FR,SA;UNTIL=20270122T145959Z"))
    expect = _weekday_dates("2026-12-04", "2027-01-22", (4, 5))
    occ = _expand_rrule(ev["rrule"], "2026-12-04", "08:00") if ev else []
    dates = [o.date().isoformat() for o in occ]
    checks.append((f"v1.8-1: dateutil 전개 {len(occ)}회 · 달력 계산 {len(expect)}회와 일치",
                   bool(occ) and dates == expect))
    checks.append(("v1.8-1: 마지막 발생 2027-01-22 08:00 · 1/23 없음",
                   bool(occ) and occ[-1].isoformat().startswith("2027-01-22T08:00")
                   and "2027-01-23" not in dates))
    old = _expand_rrule("FREQ=WEEKLY;BYDAY=FR,SA;UNTIL=20270122T235959Z", "2026-12-04", "08:00")
    checks.append(("v1.8-1: 회귀 방지 — 구 형식(235959Z)이면 1/23 08:00이 한 번 더 생김이 전개에서 확인됨",
                   len(old) == len(expect) + 1 and old[-1].date().isoformat() == "2027-01-23"))
    ics1 = tools.call_tool("export_ics_calendar", {"text": RECUR_MORNING_TEXT, "base_date": BASE, "ics": "compact"})
    raw1 = ics1["ics"].replace("\r\n ", "")
    rrule1 = [l for l in raw1.split("\r\n") if l.startswith("RRULE:")]
    checks.append(("v1.8-1: ICS RRULE 줄도 UNTIL=20270122T145959Z",
                   rrule1 == ["RRULE:FREQ=WEEKLY;BYDAY=FR,SA;UNTIL=20270122T145959Z"]))
    checks.append(("v1.8-1: 구글 캘린더 링크 recur에도 같은 UNTIL",
                   any(u.endswith("&recur=RRULE:FREQ=WEEKLY;BYDAY=FR,SA;UNTIL=20270122T145959Z")
                       for u in ics1.get("google_links") or [])))

    # 2) '매주' 앞쪽 일정 이름
    for tag, text in (("매주 앞", RECUR_LABEL_BEFORE_TEXT), ("날짜 먼저", RECUR_LABEL_DATES_FIRST_TEXT)):
        exl = tools.call_tool("extract_deadlines", {"text": text, "base_date": BASE})
        evl = find_event(exl, "방과후 수업")
        checks.append((f"v1.8-2: {tag} — 이름 '방과후 수업'(윗줄 '겨울방학 안내'로 대체되지 않음)",
                       bool(evl) and evl["label"] == "방과후 수업"))
        checks.append((f"v1.8-2: {tag} — 첫 발생 2026-12-29 14:00 · UNTIL 유지",
                       bool(evl) and evl.get("when") == "2026-12-29 14:00"
                       and evl.get("rrule", "").endswith("UNTIL=20270122T145959Z")))
    ics2 = tools.call_tool("export_ics_calendar", {"text": RECUR_LABEL_BEFORE_TEXT, "base_date": BASE, "ics": "compact"})
    raw2 = ics2["ics"].replace("\r\n ", "")
    checks.append(("v1.8-2: ICS SUMMARY가 '방과후 수업'", "SUMMARY:[챙김] 방과후 수업" in raw2))

    # 3) '~까지' 종료일만 적힌 반복
    exu = tools.call_tool("extract_deadlines", {"text": RECUR_UNTIL_ONLY_TEXT, "base_date": BASE})
    evu = find_event(exu, "방과후 수업")
    checks.append(("v1.8-3: 종료일('까지')만 있는 반복도 1건으로 남음",
                   len(exu["events"]) == 1 and bool(evu)))
    checks.append(("v1.8-3: 시작은 기준일 이후 첫 해당 요일 2026-12-01 14:00",
                   bool(evu) and evu.get("when") == "2026-12-01 14:00"))
    checks.append(("v1.8-3: RRULE FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z",
                   bool(evu) and evu.get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z"))
    checks.append(("v1.8-3: 사람용 반복 표기·종료일 함께 반환",
                   bool(evu) and evu.get("repeat") == "매주 화·목" and evu.get("until") == "2027-01-22"))
    checks.append(("v1.8-3: 종일이 아니라 14:00 시간 유지",
                   bool(evu) and "14:00" in evu.get("when", "") and not evu.get("when", "").endswith("00:00")))
    checks.append(("v1.8-3: 기간 있는 반복에 '끝나는 날이 없어' 경고 없음",
                   not any("끝나는 날이 없어" in w for w in exu.get("warnings") or [])))
    exp3 = _weekday_dates("2026-12-01", "2027-01-22", (1, 3))
    occ3 = _expand_rrule(evu["rrule"], "2026-12-01", "14:00") if evu else []
    dates3 = [o.date().isoformat() for o in occ3]
    checks.append((f"v1.8-3: dateutil 전개 {len(occ3)}회 · 마지막 {exp3[-1]} 14:00(1/23 이후 없음)",
                   bool(occ3) and dates3 == exp3 and occ3[-1].strftime("%H:%M") == "14:00"))

    # 4) 부정 필터 — 괄호 안 '없음'은 무시
    exp_ = tools.call_tool("extract_deadlines", {"text": RECUR_PAREN_TEXT, "base_date": BASE})
    labels = [e["label"] for e in exp_["events"]]
    checks.append(("v1.8-4: '매주 수요일 체육 수업 (별도 준비물 없음)'이 0건으로 걸러지지 않음",
                   labels == ["체육 수업"]))
    checks.append(("v1.8-4: 괄호 밖 '매주 금요일 휴무' 줄은 그대로 제외",
                   len(labels) == 1 and all("휴무" not in l for l in labels)))
    checks.append(("v1.8-4: 체육 수업은 BYDAY=WE 반복",
                   (exp_["events"][0] if exp_["events"] else {}).get("rrule") == "FREQ=WEEKLY;BYDAY=WE"))
    checks.append(("v1.8-4: 괄호 안 문구가 일정 이름에 남지 않음",
                   all("준비물" not in l for l in labels)))

    # 5) 종일 반복은 UNTIL도 DATE 형식
    exa = tools.call_tool("extract_deadlines", {"text": RECUR_ALLDAY_TEXT, "base_date": BASE})
    eva = find_event(exa, "겨울방학 특강")
    checks.append(("v1.8-5: 종일 반복 RRULE UNTIL=20270122(DATE 형식, 시각·Z 없음)",
                   bool(eva) and eva.get("rrule") == "FREQ=WEEKLY;BYDAY=FR;UNTIL=20270122"))
    exp5 = _weekday_dates("2026-12-04", "2027-01-22", (4,))
    occ5 = _expand_rrule(eva["rrule"], "2026-12-04", None) if eva else []
    checks.append((f"v1.8-5: dateutil 전개 {len(occ5)}회 · 마지막 {exp5[-1]}(종료일 포함, 1/29 없음)",
                   bool(occ5) and [o.date().isoformat() for o in occ5] == exp5))
    ics5 = tools.call_tool("export_ics_calendar", {"text": RECUR_ALLDAY_TEXT, "base_date": BASE, "ics": "compact"})
    raw5 = ics5["ics"].replace("\r\n ", "")
    checks.append(("v1.8-5: ICS가 DTSTART;VALUE=DATE + RRULE(DATE UNTIL)",
                   "DTSTART;VALUE=DATE:20261204" in raw5
                   and "RRULE:FREQ=WEEKLY;BYDAY=FR;UNTIL=20270122" in raw5))

    # 6) 응답 길이·지문·보안·버전
    new_docs = (RECUR_MORNING_TEXT, RECUR_LABEL_BEFORE_TEXT, RECUR_LABEL_DATES_FIRST_TEXT,
                RECUR_UNTIL_ONLY_TEXT, RECUR_PAREN_TEXT, RECUR_ALLDAY_TEXT)
    sizes = [len(json.dumps(tools.call_tool("analyze_notice", {"text": t, "base_date": BASE}), ensure_ascii=False))
             for t in new_docs]
    checks.append((f"v1.8-6: 새 문서 analyze_notice도 2,000자 이하(최대 {max(sizes):,}자)",
                   all(v <= SIZE_LIMIT for v in sizes)))
    fps = {sid: util.short_fp(tools.run_all({"text": read(fname), "base_date": BASE})["fingerprint"])
           for sid, fname, _l in SAMPLES}
    checks.append(("v1.8-6: 샘플 s1~s5 지문 v1.7과 동일(반복 표기 없는 문서는 결과 불변)",
                   fps == {"s1": "de8f9815", "s2": "e75101bb", "s3": "1b6a549b",
                          "s4": "1bc4ea0e", "s5": "00f09493"}))
    banned = ("하세요", "하십시오", "하시오", "부르세요", "먼저", "이어서",
              "호출하", "사용하", "권장", "선행", "순서", "우선")
    texts = [srv.INSTRUCTIONS]
    for tool in tools.TOOLS:
        texts += [tool["name"], tool["title"], tool["description"]] + _schema_texts(tool["inputSchema"])
    checks.append(("v1.8-6: INSTRUCTIONS·도구 설명에 명령형·호출 순서 표현 0건",
                   not any(b in t for t in texts for b in banned)))
    checks.append(("v1.8-6: INSTRUCTIONS에 UNTIL 형식(T145959Z·DATE) 서술 포함",
                   "T145959Z" in srv.INSTRUCTIONS))
    needles = ("홍길동", "테스트직업", "테스트기관", "010-0000-0000", "test-user")
    haystack = "".join(new_docs)
    checks.append(("v1.8-6: 새 테스트 문서에 개인정보 0건", not any(n in haystack for n in needles)))
    checks.append(("v1.8-6: __version__ 1.10.0 이상 유지(반복 일정 수정 유지)", _version_at_least(1, 10, 0)))
    return checks


def v19_checks() -> list[tuple[str, bool]]:
    """v1.9 — 한 줄 안내문의 문장형 마감·준비물 파싱 + 반복 마지막 실제 회차(last) 안내."""
    checks: list[tuple[str, bool]] = []
    try:
        _expand_rrule("FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z", "2026-12-29", "14:00")
        dateutil_ok = True
    except Exception:  # noqa: BLE001 - 도구가 없으면 전개 대조만 건너뛴다
        dateutil_ok = False
    checks.append(("v1.9-0: RRULE 전개 검증 도구(python-dateutil) 사용 가능", dateutil_ok))

    # 1) 한 줄로 붙여 들어온 문서 — 문장형 마감·한 줄 준비물
    an = tools.call_tool("analyze_notice", {"text": ONE_LINE_TEXT, "base_date": BASE})
    signup = find_event(an, "참가신청")
    checks.append(("v1.9-1: '참가신청은 12월 10일까지'를 신청 마감 일정으로 인식",
                   bool(signup) and signup["when"] == "2026-12-10" and signup["kind"] == "신청·접수"
                   and signup.get("deadline") is True))
    checks.append(("v1.9-1: 그 마감이 D-9로 계산됨(기준일 2026-12-01)",
                   bool(signup) and signup.get("d_day") == "D-9"))
    checks.append(("v1.9-1: 일정 2건·마감 1건 집계(반복 수업 1 + 신청 마감 1)",
                   an["counts"]["events"] == 2 and an["counts"]["deadlines"] == 1))
    checks.append(("v1.9-1: 요약이 가장 가까운 마감으로 참가신청 12/10을 밝힘",
                   "12/10" in an["document"]["summary"] and "참가신청" in an["document"]["summary"]))
    sup = next((r for r in an["todo"] if r["cat"] == "준비물"), None)
    checks.append(("v1.9-1: 한 줄 '준비물: 실내화, 필기도구.'을 준비물 2개로 추출",
                   an["counts"]["supplies"] == 2 and bool(sup) and sup["item"].startswith("준비물 2개: ")
                   and "실내화" in sup["item"] and "필기도구" in sup["item"]))
    cl = tools.call_tool("build_checklist", {"text": ONE_LINE_TEXT, "base_date": BASE})
    by_name = {it["item"]: it for it in cl["items"]}
    checks.append(("v1.9-1: 체크리스트에 실내화·필기도구가 각각 준비물로 담김",
                   by_name.get("실내화", {}).get("cat") == "준비물"
                   and by_name.get("필기도구", {}).get("cat") == "준비물"))
    checks.append(("v1.9-1: '참가신청 마감 확인' 항목이 12/10 기한으로 담김",
                   any(it["item"].startswith("참가신청") and it.get("due") == "12/10" for it in cl["items"])))
    checks.append(("v1.9-1: 준비물 라벨에 뒷문장('참가신청은 12월 10일까지')이 섞이지 않음",
                   all("신청" not in it["item"] and "12월" not in it["item"]
                       for it in cl["items"] if it["cat"] == "준비물")))

    # 2) 반복 일정은 그대로 + 마지막 실제 회차
    cls = find_event(an, "방과후 수업")
    checks.append(("v1.9-2: 반복 일정(매주 화·목 14:00 12/29~1/22)이 그대로 유지",
                   bool(cls) and cls["when"] == "2026-12-29 14:00"
                   and cls.get("rrule") == "FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270122T145959Z"
                   and cls.get("repeat") == "매주 화·목"))
    checks.append(("v1.9-2: 마지막 실제 회차 last = 2027-01-21(목)",
                   bool(cls) and cls.get("last") == "2027-01-21(목)"))
    checks.append(("v1.9-2: until_note에 마지막 회차·기간 끝을 함께 표시",
                   bool(cls) and cls.get("until_note") == "마지막 회차 2027-01-21(목) · 기간 끝 2027-01-22(금)"))
    checks.append(("v1.9-2: '마지막 회차가 기간 표기 끝과 다르다' 경고",
                   any("실제 마지막 회차는 2027-01-21(목)" in w and "2027-01-22" in w
                       for w in an.get("warnings") or [])))
    if dateutil_ok and cls:
        occ = _expand_rrule(cls["rrule"], "2026-12-29", "14:00")
        last = occ[-1].date().isoformat() if occ else "없음"
        checks.append((f"v1.9-2: RRULE 전개와 대조 — 마지막 {last}(계산값 2027-01-21 14:00)",
                       bool(occ) and last == "2027-01-21" and occ[-1].strftime("%H:%M") == "14:00"))
        checks.append(("v1.9-2: 전개에 기간 끝 2027-01-22(금) 일정은 없음",
                       all(o.date().isoformat() != "2027-01-22" for o in occ)))
    more = tools.call_tool("extract_deadlines", {"text": RECUR_MORNING_TEXT, "base_date": BASE})
    m_ev = find_event(more, "수영")
    checks.append(("v1.9-2: 기간 끝이 마지막 회차와 같은 때는 last=2027-01-22(금)·until_note 없음",
                   bool(m_ev) and m_ev.get("last") == "2027-01-22(금)" and "until_note" not in m_ev))
    ut = tools.call_tool("extract_deadlines", {"text": RECUR_UNTIL_ONLY_TEXT, "base_date": BASE})
    u_ev = find_event(ut, "방과후 수업")
    checks.append(("v1.9-2: '~까지'만 적힌 반복도 last=2027-01-21(목)",
                   bool(u_ev) and u_ev.get("last") == "2027-01-21(목)"))
    bi = tools.call_tool("extract_deadlines", {"text": BIWEEK_PERIOD_TEXT, "base_date": BASE})
    b_ev = find_event(bi, "상담")
    checks.append(("v1.9-2: 격주 반복(12/4~1/29)의 마지막 회차는 격주 간격 그대로 2027-01-29(금)",
                   bool(b_ev) and b_ev.get("last") == "2027-01-29(금)"))
    endless = tools.call_tool("extract_deadlines", {"text": RECURRENCE_TEXT, "base_date": BASE})
    checks.append(("v1.9-2: 끝나는 날이 없는 반복에는 last를 만들지 않음",
                   all("last" not in e for e in endless["events"] if e.get("rrule"))))
    reuse = tools.call_tool("extract_deadlines", {"analysis": an, "base_date": BASE})
    r_ev = next((e for e in reuse["events"] if e["label"] == "방과후 수업"), None)
    checks.append(("v1.9-2: analysis로 이어받아도 last 유지",
                   bool(r_ev) and r_ev.get("last") == "2027-01-21(목)"))

    # 3) 한 줄에 여러 문장·여러 종류
    multi = tools.call_tool("build_checklist", {"text": SENTENCE_MULTI_TEXT, "base_date": BASE})
    names = {it["item"]: it["cat"] for it in multi["items"]}
    checks.append(("v1.9-3: 한 줄에서 준비물·서류를 각각 추출",
                   names.get("실내화") == "준비물" and names.get("참가 동의서 1부") == "서류"))
    m_ex = tools.call_tool("extract_deadlines", {"text": SENTENCE_MULTI_TEXT, "base_date": BASE})
    deadline = find_event(m_ex, "신청 마감")
    checks.append(("v1.9-3: '신청 마감: 12/10 18:00'을 신청 마감(18:00)으로 인식",
                   bool(deadline) and deadline["when"] == "2026-12-10 18:00"
                   and deadline["kind"] == "신청·접수" and deadline.get("deadline") is True))
    checks.append(("v1.9-3: 한 줄 문서에서 일정은 2건(반복 1 + 신청 마감 1)", m_ex["count"] == 2))
    checks.append(("v1.9-3: 항목 라벨이 다른 문장을 삼키지 않음",
                   all("12" not in k and "동의서" not in k and "신청" not in k
                       for k, cat in names.items() if cat == "준비물")))

    # 4) '~까지 신청' — 행동이 날짜 뒤에 와도 신청 마감으로 본다
    tail = tools.call_tool("extract_deadlines", {"text": TAIL_ACTION_TEXT, "base_date": BASE})
    t_ev = find_event(tail, "봉사활동")
    checks.append(("v1.9-4: '봉사활동은 12월 10일까지 신청'을 신청 마감으로 인식",
                   bool(t_ev) and t_ev["kind"] == "신청·접수" and t_ev.get("deadline") is True
                   and t_ev["when"] == "2026-12-10"))
    checks.append(("v1.9-4: 일정 이름이 '봉사활동 신청'(행동을 이름에 붙임)",
                   bool(t_ev) and t_ev["label"] == "봉사활동 신청"))
    t_cl = tools.call_tool("build_checklist", {"text": TAIL_ACTION_TEXT, "base_date": BASE})
    checks.append(("v1.9-4: 체크리스트 신청 항목으로 12/10 기한이 붙음",
                   any(it["cat"] == "신청" and it.get("due") == "12/10" for it in t_cl["items"])))

    # 5) 날짜가 없는 뒷문장은 일정으로 만들지 않는다(오탑 방지)
    none_ev = tools.call_tool("extract_deadlines", {"text": ONE_LINE_NO_DATE_TEXT, "base_date": BASE})
    checks.append(("v1.9-5: 반복 줄 뒤 비용 문장은 일정으로 만들지 않음(1건)",
                   none_ev["count"] == 1 and none_ev["events"][0].get("rrule")))

    # 6) 응답 길이·회귀·버전
    sizes = [len(json.dumps(tools.call_tool("analyze_notice", {"text": t, "base_date": BASE}),
                            ensure_ascii=False))
             for t in (ONE_LINE_TEXT, SENTENCE_MULTI_TEXT)]
    checks.append((f"v1.9-5: 한 줄 문서 analyze_notice도 2,000자 이하(최대 {max(sizes):,}자)",
                   all(v <= SIZE_LIMIT for v in sizes)))
    fps = {sid: util.short_fp(tools.run_all({"text": read(fname), "base_date": BASE})["fingerprint"])
           for sid, fname, _l in SAMPLES}
    checks.append(("v1.9-5: 샘플 s1~s5 지문 그대로(반복·한 줄 표기 없는 문서는 결과 불변)",
                   fps == {"s1": "de8f9815", "s2": "e75101bb", "s3": "1b6a549b",
                           "s4": "1bc4ea0e", "s5": "00f09493"}))
    banned = ("하세요", "하십시오", "하시오", "부르세요", "먼저", "이어서",
              "호출하", "사용하", "권장", "선행", "순서", "우선")
    texts = [srv.INSTRUCTIONS]
    for tool in tools.TOOLS:
        texts += [tool["name"], tool["title"], tool["description"]] + _schema_texts(tool["inputSchema"])
    checks.append(("v1.9-5: INSTRUCTIONS·도구 설명에 명령형·호출 순서 표현 0건",
                   not any(b in t for t in texts for b in banned)))
    checks.append(("v1.9-5: INSTRUCTIONS에 마지막 회차(last) 서술 포함",
                   "last" in srv.INSTRUCTIONS and "문장형 마감" in srv.INSTRUCTIONS))
    needles = ("홍길동", "테스트직업", "테스트기관", "010-0000-0000", "test-user")
    haystack = ONE_LINE_TEXT + SENTENCE_MULTI_TEXT + ONE_LINE_NO_DATE_TEXT + BIWEEK_PERIOD_TEXT + TAIL_ACTION_TEXT
    checks.append(("v1.9-5: 새 테스트 문서에 개인정보 0건", not any(n in haystack for n in needles)))
    checks.append(("v1.9-5: __version__ 1.10.0 이상 유지(버전 형식 유지)", _version_at_least(1, 10, 0)))
    return checks


def v110_checks() -> list[tuple[str, bool]]:
    """v1.10 — '마감 마감' 중복 제거 + 라벨만 '신청 마감'인 줄의 문맥 이름 보완."""
    checks: list[tuple[str, bool]] = []

    # 1) 제목 문맥 — '신청 마감: 12/2 17:00' → '학부모 상담 신청 마감'
    t1 = tools.call_tool("extract_deadlines", {"text": DEADLINE_TITLE_TEXT, "base_date": BASE})
    ev1 = find_event(t1, "신청 마감")
    checks.append(("v1.10-1: '신청 마감' 라벨에 제목 문맥을 붙여 '학부모 상담 신청 마감'",
                   bool(ev1) and ev1["label"] == "학부모 상담 신청 마감"))
    checks.append(("v1.10-1: 날짜·종류·마감 표시는 그대로(12/2 17:00 · 신청·접수 · 마감)",
                   bool(ev1) and ev1["when"] == "2026-12-02 17:00" and ev1["kind"] == "신청·접수"
                   and ev1.get("deadline") is True))
    checks.append(("v1.10-1: D-day 계산 그대로(D-1)", bool(ev1) and ev1["d_day"] == "D-1"))
    an1 = tools.call_tool("analyze_notice", {"text": DEADLINE_TITLE_TEXT, "base_date": BASE})
    checks.append(("v1.10-1: 요약이 무엇을 신청하는지 밝힘('학부모 상담 신청 마감')",
                   "학부모 상담 신청 마감" in an1["document"]["summary"]))
    c1 = tools.call_tool("build_checklist", {"text": DEADLINE_TITLE_TEXT, "base_date": BASE})
    labels1 = [it["item"] for it in c1["items"]]
    checks.append(("v1.10-1: 체크리스트 항목 = '학부모 상담 신청 마감 확인'('마감 마감' 없음)",
                   "학부모 상담 신청 마감 확인" in labels1))
    dump1 = json.dumps([an1, c1], ensure_ascii=False)
    checks.append(("v1.10-1: analyze·체크리스트 응답 어디에도 '마감 마감' 0건", "마감 마감" not in dump1))
    ics1 = tools.call_tool("export_ics_calendar", {"text": DEADLINE_TITLE_TEXT, "base_date": BASE, "ics": "compact"})
    checks.append(("v1.10-1: 캘린더 일정 이름도 '학부모 상담 신청 마감'",
                   "SUMMARY:[챙김] 학부모 상담 신청 마감" in ics1["ics"].replace("\r\n ", "")))

    # 2) 가까운 소제목 문맥 — 이미 '신청'이 든 소제목과 겹치지 않게
    t2 = tools.call_tool("extract_deadlines", {"text": DEADLINE_SUBHEAD_TEXT, "base_date": BASE})
    ev2 = find_event(t2, "신청 마감")
    checks.append(("v1.10-2: 윗 소제목('방과후 특강 신청')을 살려 '방과후 특강 신청 마감'",
                   bool(ev2) and ev2["label"] == "방과후 특강 신청 마감"))
    checks.append(("v1.10-2: 소제목의 '신청'과 겹쳐 '신청 신청'이 되지 않음",
                   bool(ev2) and "신청 신청" not in ev2["label"]))
    checks.append(("v1.10-2: 마감 시각·D-day 그대로(12/4 18:00 · D-3)",
                   bool(ev2) and ev2["when"] == "2026-12-04 18:00" and ev2["d_day"] == "D-3"))
    c2 = tools.call_tool("build_checklist", {"text": DEADLINE_SUBHEAD_TEXT, "base_date": BASE})
    checks.append(("v1.10-2: 체크리스트 항목 = '방과후 특강 신청 마감 확인'",
                   "방과후 특강 신청 마감 확인" in [it["item"] for it in c2["items"]]))

    # 3) 문맥이 없으면 억지로 만들지 않는다
    t3 = tools.call_tool("extract_deadlines", {"text": DEADLINE_NO_CONTEXT_TEXT, "base_date": BASE})
    ev3 = find_event(t3, "신청 마감")
    checks.append(("v1.10-3: 문맥이 없으면 이름은 '신청 마감' 그대로", bool(ev3) and ev3["label"] == "신청 마감"))
    c3 = tools.call_tool("build_checklist", {"text": DEADLINE_NO_CONTEXT_TEXT, "base_date": BASE})
    labels3 = [it["item"] for it in c3["items"]]
    checks.append(("v1.10-3: 체크리스트는 '신청 마감 확인'(예전 '신청 마감 마감 확인' 아님)",
                   "신청 마감 확인" in labels3 and not any("마감 마감" in l for l in labels3)))

    # 4) 이미 대상이 든 이름은 그대로
    t4 = tools.call_tool("extract_deadlines", {"text": DEADLINE_NAMED_TEXT, "base_date": BASE})
    ev4 = find_event(t4, "수강 신청 마감")
    checks.append(("v1.10-4: '수강 신청 마감'은 문맥을 더 붙이지 않음", bool(ev4) and ev4["label"] == "수강 신청 마감"))
    c4 = tools.call_tool("build_checklist", {"text": DEADLINE_NAMED_TEXT, "base_date": BASE})
    checks.append(("v1.10-4: 체크리스트 = '수강 신청 마감 확인'",
                   "수강 신청 마감 확인" in [it["item"] for it in c4["items"]]))

    # 5) 한 줄 문서(v1.9) 동작 유지 — 문장형 '신청 마감'도 '마감 마감' 없이 할 일로
    cl9 = tools.call_tool("build_checklist", {"text": SENTENCE_MULTI_TEXT, "base_date": BASE})
    checks.append(("v1.10-5: 한 줄 문서의 '신청 마감' 할 일도 '마감 마감' 없이 담김",
                   any(it["cat"] == "신청" and it["item"].endswith("신청 마감 확인")
                       and "마감 마감" not in it["item"] for it in cl9["items"])))

    # 6) 응답 길이·회귀·버전
    sizes = [len(json.dumps(tools.call_tool("analyze_notice", {"text": t, "base_date": BASE}),
                            ensure_ascii=False))
             for t in (DEADLINE_TITLE_TEXT, DEADLINE_SUBHEAD_TEXT, DEADLINE_NO_CONTEXT_TEXT, DEADLINE_NAMED_TEXT)]
    checks.append((f"v1.10-5: 새 문서 analyze_notice도 2,000자 이하(최대 {max(sizes):,}자)",
                   all(v <= SIZE_LIMIT for v in sizes)))
    fps = {sid: util.short_fp(tools.run_all({"text": read(fname), "base_date": BASE})["fingerprint"])
           for sid, fname, _l in SAMPLES}
    checks.append(("v1.10-5: 샘플 s1~s5 지문 불변(de8f9815·e75101bb·1b6a549b·1bc4ea0e·00f09493)",
                   fps == {"s1": "de8f9815", "s2": "e75101bb", "s3": "1b6a549b",
                           "s4": "1bc4ea0e", "s5": "00f09493"}))
    banned = ("하세요", "하십시오", "하시오", "부르세요", "먼저", "이어서",
              "호출하", "사용하", "권장", "선행", "순서", "우선")
    texts = [srv.INSTRUCTIONS]
    for tool in tools.TOOLS:
        texts += [tool["name"], tool["title"], tool["description"]] + _schema_texts(tool["inputSchema"])
    checks.append(("v1.10-6: INSTRUCTIONS·도구 설명에 명령형·호출 순서 표현 0건",
                   not any(b in t for t in texts for b in banned)))
    needles = ("홍길동", "테스트직업", "테스트기관", "010-0000-0000", "test-user")
    haystack = DEADLINE_TITLE_TEXT + DEADLINE_SUBHEAD_TEXT + DEADLINE_NO_CONTEXT_TEXT + DEADLINE_NAMED_TEXT
    checks.append(("v1.10-6: 새 테스트 문서에 개인정보 0건", not any(n in haystack for n in needles)))
    checks.append(("v1.10-6: __version__ 1.10.0 이상(마감 중복 제거 유지)", _version_at_least(1, 10, 0)))
    return checks


def v111_checks() -> list[tuple[str, bool]]:
    """v1.11 — 경계사례 4건: 글머리표 문맥 오인식 · '마감재' 단어 · 같은 줄 앞문장 문맥 · 단독 한 줄 마감."""
    checks: list[tuple[str, bool]] = []

    # 1) 글머리표 목록은 문맥 후보에서 빼고 제목('겨울방학 방과후')을 쓴다
    t1 = tools.call_tool("extract_deadlines", {"text": BULLET_CONTEXT_TEXT, "base_date": BASE})
    ev1 = find_event(t1, "신청 마감")
    checks.append(("v1.11-1: 목록 항목('물통')이 아니라 제목을 문맥으로 써 '겨울방학 방과후 신청 마감'",
                   bool(ev1) and ev1["label"] == "겨울방학 방과후 신청 마감"))
    checks.append(("v1.11-1: 목록 항목·소제목('물통'·'준비물'·'실내화')이 이름에 끼지 않음",
                   bool(ev1) and not any(w in ev1["label"] for w in ("물통", "준비물", "실내화", "- "))))
    checks.append(("v1.11-1: 날짜·종류·마감·D-day는 그대로(12/10 · 신청·접수 · D-9)",
                   bool(ev1) and ev1["when"] == "2026-12-10" and ev1["kind"] == "신청·접수"
                   and ev1.get("deadline") is True and ev1.get("d_day") == "D-9"))
    checks.append(("v1.11-1: 일정은 1건(목록 줄을 일정으로 만들지 않음)", t1.get("count") == 1))
    c1 = tools.call_tool("build_checklist", {"text": BULLET_CONTEXT_TEXT, "base_date": BASE})
    checks.append(("v1.11-1: 체크리스트 = '겨울방학 방과후 신청 마감 확인'",
                   "겨울방학 방과후 신청 마감 확인" in [it["item"] for it in c1["items"]]))
    ics1 = tools.call_tool("export_ics_calendar", {"text": BULLET_CONTEXT_TEXT, "base_date": BASE, "ics": "compact"})
    checks.append(("v1.11-1: 캘린더 일정 이름도 '겨울방학 방과후 신청 마감'",
                   "SUMMARY:[챙김] 겨울방학 방과후 신청 마감" in ics1["ics"].replace("\r\n ", "")))

    # 2) '마감재' 같은 단어에 걸려 '마감 확인'을 잃지 않는다
    t2 = tools.call_tool("extract_deadlines", {"text": DEADLINE_WORD_TEXT, "base_date": BASE})
    ev2 = find_event(t2, "마감재")
    checks.append(("v1.11-2: 일정 이름은 '교실 바닥 마감재 교체 신청' 그대로",
                   bool(ev2) and ev2["label"] == "교실 바닥 마감재 교체 신청"))
    c2 = tools.call_tool("build_checklist", {"text": DEADLINE_WORD_TEXT, "base_date": BASE})
    labels2 = [it["item"] for it in c2["items"]]
    checks.append(("v1.11-2: 체크리스트 = '교실 바닥 마감재 교체 신청 마감 확인'('마감' 유지)",
                   "교실 바닥 마감재 교체 신청 마감 확인" in labels2))
    checks.append(("v1.11-2: 예전처럼 '교실 바닥 마감재 교체 신청 확인'으로 줄지 않음",
                   "교실 바닥 마감재 교체 신청 확인" not in labels2))
    checks.append(("v1.11-2: '마감 마감' 중복은 없음",
                   not any("마감 마감" in l for l in labels2)))
    named = tools.call_tool("build_checklist", {"text": DEADLINE_NAMED_TEXT, "base_date": BASE})
    checks.append(("v1.11-2: 이름이 '…마감'으로 끝나면 그대로 '마감 확인'만(이중 없음)",
                   "수강 신청 마감 확인" in [it["item"] for it in named["items"]]))

    # 3) 같은 줄 앞문장의 일정 이름을 문맥으로 결합
    t3 = tools.call_tool("extract_deadlines", {"text": SAME_LINE_CONTEXT_TEXT, "base_date": BASE})
    ev3 = next((e for e in t3.get("events") or [] if e["label"] == "학부모 상담 신청 마감"), None)
    checks.append(("v1.11-3: 앞문장 이름을 붙여 '학부모 상담 신청 마감'", bool(ev3)))
    checks.append(("v1.11-3: 마감 시각·종류·D-day(12/2 17:00 · 신청·접수 · D-1)",
                   bool(ev3) and ev3["when"] == "2026-12-02 17:00" and ev3["kind"] == "신청·접수"
                   and ev3.get("deadline") is True and ev3.get("d_day") == "D-1"))
    rep3 = next((e for e in t3.get("events") or [] if e["label"] == "학부모 상담"), None)
    checks.append(("v1.11-3: 앞문장의 격주 상담 일정도 그대로(12/3 15:00 · 격주 목요일)",
                   bool(rep3) and rep3["when"] == "2026-12-03 15:00" and rep3.get("repeat") == "격주 목요일"
                   and rep3.get("rrule", "").endswith("UNTIL=20270128T145959Z")))
    c3 = tools.call_tool("build_checklist", {"text": SAME_LINE_CONTEXT_TEXT, "base_date": BASE})
    checks.append(("v1.11-3: 체크리스트 = '학부모 상담 신청 마감 확인'(12/02 17:00)",
                   any(it["item"] == "학부모 상담 신청 마감 확인" and it.get("due") == "12/02 17:00"
                       for it in c3["items"])))

    # 4) 마감 한 줄만 있는 안내문도 일정 1건으로 해석
    an4 = tools.call_tool("analyze_notice", {"text": SINGLE_LINE_TEXT, "base_date": BASE})
    checks.append(("v1.11-4: 한 줄 '신청 마감: 12/2 17:00'을 ok=true로 해석(예전 invalid_input)",
                   an4.get("ok") is True))
    checks.append(("v1.11-4: 일정 1건·마감 1건으로 집계",
                   an4.get("counts", {}).get("events") == 1 and an4["counts"].get("deadlines") == 1))
    only = (an4.get("events") or [{}])[0]
    checks.append(("v1.11-4: 일정 = '신청 마감' 2026-12-02 17:00 · 마감 · D-1",
                   only.get("label") == "신청 마감" and only.get("when") == "2026-12-02 17:00"
                   and only.get("deadline") is True and only.get("d_day") == "D-1"))
    p4 = tools.call_tool("parse_notice", {"text": SINGLE_LINE_TEXT, "base_date": BASE})
    checks.append(("v1.11-4: parse_notice·extract_deadlines도 같은 입력을 받아들임",
                   p4.get("ok") is True and p4["stats"]["deadlines"] == 1
                   and tools.call_tool("extract_deadlines", {"text": SINGLE_LINE_TEXT, "base_date": BASE}).get("count") == 1))
    c4 = tools.call_tool("build_checklist", {"text": SINGLE_LINE_TEXT, "base_date": BASE})
    checks.append(("v1.11-4: 체크리스트 = '신청 마감 확인'",
                   "신청 마감 확인" in [it["item"] for it in c4["items"]]))
    checks.append(("v1.11-4: 빈 원문·한두 글자는 여전히 invalid_input",
                   tools.call_tool("analyze_notice", {"text": "  ", "base_date": BASE}).get("ok") is False
                   and tools.call_tool("analyze_notice", {"text": "짧음", "base_date": BASE}).get("ok") is False))

    # 5) 회귀 — 샘플 5종 지문 불변·응답 길이·버전
    fps = {sid: util.short_fp(tools.run_all({"text": read(fname), "base_date": BASE})["fingerprint"])
           for sid, fname, _l in SAMPLES}
    checks.append(("v1.11-5: 샘플 s1~s5 지문 100% 불변(de8f9815·e75101bb·1b6a549b·1bc4ea0e·00f09493)",
                   fps == {"s1": "de8f9815", "s2": "e75101bb", "s3": "1b6a549b",
                           "s4": "1bc4ea0e", "s5": "00f09493"}))
    sizes = [len(json.dumps(tools.call_tool("analyze_notice", {"text": t, "base_date": BASE}),
                            ensure_ascii=False))
             for t in (BULLET_CONTEXT_TEXT, DEADLINE_WORD_TEXT, SAME_LINE_CONTEXT_TEXT, SINGLE_LINE_TEXT)]
    checks.append((f"v1.11-5: 새 문서 analyze_notice도 2,000자 이하(최대 {max(sizes):,}자)",
                   all(v <= SIZE_LIMIT for v in sizes)))
    runs = [tools.call_tool("analyze_notice", {"text": SAME_LINE_CONTEXT_TEXT, "base_date": BASE}) for _ in range(3)]
    checks.append(("v1.11-5: 같은 입력 3회 재실행 지문 동일", len({r["fingerprint"] for r in runs}) == 1))
    needles = ("홍길동", "테스트직업", "테스트기관", "010-0000-0000", "test-user")
    haystack = BULLET_CONTEXT_TEXT + DEADLINE_WORD_TEXT + SAME_LINE_CONTEXT_TEXT + SINGLE_LINE_TEXT
    checks.append(("v1.11-5: 새 테스트 문서에 개인정보 0건", not any(n in haystack for n in needles)))
    checks.append(("v1.11-6: __version__ 1.11.0 이상(경계사례 수정 유지)", _version_at_least(1, 11, 0)))
    checks.append(("v1.11-6: 버전 형식(숫자.숫자.숫자) 유지", re.fullmatch(r"\d+\.\d+\.\d+", __version__) is not None))
    return checks


def v112_checks() -> list[tuple[str, bool]]:
    """v1.12 — 마감 이름의 문맥: 같은 줄 앞문장 · 쉼표 목록 줄 · '※' 참고 줄 · '○○' 기관 자리표시자."""
    checks: list[tuple[str, bool]] = []

    def label_of(text: str, kw: str = "마감") -> str | None:
        ev = find_event(tools.call_tool("extract_deadlines", {"text": text, "base_date": BASE}), kw)
        return ev["label"] if ev else None

    # 1) 같은 줄 앞문장
    t1 = tools.call_tool("extract_deadlines", {"text": PRIOR_STATEMENT_TEXT, "base_date": BASE})
    ev1 = find_event(t1, "신청 마감")
    checks.append(("v1.12-1: '…운영합니다. 신청 마감' → '겨울방학 독서교실 신청 마감'",
                   bool(ev1) and ev1["label"] == "겨울방학 독서교실 신청 마감"))
    checks.append(("v1.12-1: 앞문장 서술어('운영합니다'·마침표)가 이름에 끼지 않음",
                   bool(ev1) and not any(w in ev1["label"] for w in ("운영합니다", "을 운영", ".", "다 "))))
    checks.append(("v1.12-1: 날짜·종류·마감·D-day는 그대로(12/10 · 신청·접수 · D-9)",
                   bool(ev1) and ev1["when"] == "2026-12-10" and ev1["kind"] == "신청·접수"
                   and ev1.get("deadline") is True and ev1.get("d_day") == "D-9"))
    c1 = tools.call_tool("build_checklist", {"text": PRIOR_STATEMENT_TEXT, "base_date": BASE})
    checks.append(("v1.12-1: 체크리스트 = '겨울방학 독서교실 신청 마감 확인'",
                   "겨울방학 독서교실 신청 마감 확인" in [it["item"] for it in c1["items"]]))
    checks.append(("v1.12-1: 앞문장이 '준비물: 실내화, 물통'이면 이름은 '신청 마감' 그대로",
                   label_of(PRIOR_LABEL_LIST_TEXT) == "신청 마감"))
    checks.append(("v1.12-1: 대상이 없는 설명 문장('희망자에 한해 진행합니다')은 문맥으로 쓰지 않음",
                   label_of(PRIOR_EXPLAIN_TEXT) == "신청 마감"))
    checks.append(("v1.12-1: 대상이 든 라벨('참가 신청')은 앞문장 없이 그대로",
                   label_of(PRIOR_PLAIN_LABEL_TEXT, "신청") == "참가 신청"))
    t1r = tools.call_tool("extract_deadlines", {"text": PRIOR_REC_SKIP_TEXT, "base_date": BASE})
    checks.append(("v1.12-1: 반복 줄에서 준비물 문장을 건너뛰고 '학부모 상담 신청 마감'",
                   find_event(t1r, "마감") is not None and find_event(t1r, "마감")["label"] == "학부모 상담 신청 마감"))
    rep = next((e for e in t1r.get("events") or [] if e["label"] == "학부모 상담"), None)
    checks.append(("v1.12-1: 같은 줄 격주 상담 반복 일정도 그대로(12/3 15:00 · 격주 목요일)",
                   bool(rep) and rep["when"] == "2026-12-03 15:00" and rep.get("repeat") == "격주 목요일"))
    td = tools.call_tool("extract_deadlines", {"text": DOTTED_DATE_TEXT, "base_date": BASE})
    evd = next((e for e in td.get("events") or [] if e["when"].startswith("2026-12-10")), None)
    checks.append(("v1.12-1: 날짜 표기 마침표('2026. 12. 10.')에서 문장을 끊지 않고 이름 = '현장학습 일시'",
                   bool(evd) and evd["label"] == "현장학습 일시"))

    # 2) 쉼표 목록 줄
    checks.append(("v1.12-2: 쉼표 목록 줄('실내화, 물통, 세면도구')이 아니라 제목 → '겨울 캠프 신청 마감'",
                   label_of(COMMA_LIST_CONTEXT_TEXT) == "겨울 캠프 신청 마감"))

    # 3) '※' 참고 줄
    checks.append(("v1.12-3: '※ 우천 시 연기' 줄이 아니라 제목 → '겨울 캠프 신청 마감'",
                   label_of(NOTE_LINE_CONTEXT_TEXT) == "겨울 캠프 신청 마감"))

    # 4) '○○' 기관 자리표시자
    checks.append(("v1.12-4: '○○초등학교 학부모 상담' → '학부모 상담 신청 마감'(기관 이름째 제거)",
                   label_of(ORG_PLACEHOLDER_TEXT) == "학부모 상담 신청 마감"))
    checks.append(("v1.12-4: 띄어 쓴 '○ 물통'은 여전히 목록 → '겨울 캠프 신청 마감'",
                   label_of(CIRCLE_BULLET_TEXT) == "겨울 캠프 신청 마감"))
    ics4 = tools.call_tool("export_ics_calendar", {"text": ORG_PLACEHOLDER_TEXT, "base_date": BASE, "ics": "compact"})
    checks.append(("v1.12-4: 캘린더 일정 이름도 '학부모 상담 신청 마감'",
                   "SUMMARY:[챙김] 학부모 상담 신청 마감" in ics4["ics"].replace("\r\n ", "")))

    # 5) 회귀 — v1.11 경계사례 결과·샘플 지문·응답 길이·버전
    checks.append(("v1.12-5: v1.11 경계사례 결과 유지(물통 → '겨울방학 방과후 신청 마감'·한 줄 → '학부모 상담 신청 마감')",
                   label_of(BULLET_CONTEXT_TEXT) == "겨울방학 방과후 신청 마감"
                   and label_of(SAME_LINE_CONTEXT_TEXT) == "학부모 상담 신청 마감"
                   and label_of(SINGLE_LINE_TEXT) == "신청 마감"))
    fps = {sid: util.short_fp(tools.run_all({"text": read(fname), "base_date": BASE})["fingerprint"])
           for sid, fname, _l in SAMPLES}
    checks.append(("v1.12-5: 샘플 s1~s5 지문 100% 불변(de8f9815·e75101bb·1b6a549b·1bc4ea0e·00f09493)",
                   fps == {"s1": "de8f9815", "s2": "e75101bb", "s3": "1b6a549b",
                           "s4": "1bc4ea0e", "s5": "00f09493"}))
    new_docs = (PRIOR_STATEMENT_TEXT, PRIOR_LABEL_LIST_TEXT, PRIOR_EXPLAIN_TEXT, PRIOR_PLAIN_LABEL_TEXT,
                PRIOR_REC_SKIP_TEXT, DOTTED_DATE_TEXT, COMMA_LIST_CONTEXT_TEXT, NOTE_LINE_CONTEXT_TEXT,
                ORG_PLACEHOLDER_TEXT, CIRCLE_BULLET_TEXT)
    sizes = [len(json.dumps(tools.call_tool("analyze_notice", {"text": t, "base_date": BASE}),
                            ensure_ascii=False)) for t in new_docs]
    checks.append((f"v1.12-5: 새 문서 analyze_notice도 2,000자 이하(최대 {max(sizes):,}자)",
                   all(v <= SIZE_LIMIT for v in sizes)))
    runs = [tools.call_tool("analyze_notice", {"text": PRIOR_REC_SKIP_TEXT, "base_date": BASE}) for _ in range(3)]
    checks.append(("v1.12-5: 같은 입력 3회 재실행 지문 동일", len({r["fingerprint"] for r in runs}) == 1))
    checks.append(("v1.12-6: __version__ = 1.12.0", __version__ == "1.12.0"))
    return checks


def v112b_checks() -> list[tuple[str, bool]]:
    """v1.12 보완 — 시각 뒤 마침표('HH:MM.')에서 문장을 끊는다. 날짜 표기('2026. 12. 10.')는 그대로 보호."""
    checks: list[tuple[str, bool]] = []

    t = tools.call_tool("extract_deadlines", {"text": TIME_SENT_END_TEXT, "base_date": BASE})
    events = t.get("events") or []
    meeting = next((e for e in events if e["label"] == "학부모 상담"), None)
    deadline = find_event(t, "마감")
    checks.append(("v1.12-7: '학부모 상담 12/3 15:00. 신청 마감: 12/2 17:00' — 상담 시각 = 15:00(마감 17:00 혼입 없음)",
                   bool(meeting) and meeting["when"] == "2026-12-03 15:00"))
    checks.append(("v1.12-7: 상담 일정 이름에 시각·마감 문구가 붙지 않음('학부모 상담')",
                   bool(meeting) and meeting["label"] == "학부모 상담"))
    checks.append(("v1.12-7: 마감 일정 = '학부모 상담 신청 마감' · 2026-12-02 17:00 · D-1",
                   bool(deadline) and deadline["label"] == "학부모 상담 신청 마감"
                   and deadline["when"] == "2026-12-02 17:00" and deadline.get("d_day") == "D-1"))
    checks.append(("v1.12-7: 마감 이름에 '15:00'·마침표 없이 '신청 마감' 한 번만",
                   bool(deadline) and "15:00" not in deadline["label"] and "." not in deadline["label"]
                   and deadline["label"].count("신청 마감") == 1))
    c = tools.call_tool("build_checklist", {"text": TIME_SENT_END_TEXT, "base_date": BASE})
    checks.append(("v1.12-7: 체크리스트에 '학부모 상담 신청 마감 확인'",
                   "학부모 상담 신청 마감 확인" in [it["item"] for it in c["items"]]))
    ics = tools.call_tool("export_ics_calendar", {"text": TIME_SENT_END_TEXT, "base_date": BASE, "ics": "compact"})
    body = ics["ics"].replace("\r\n ", "")
    checks.append(("v1.12-7: 캘린더 DTSTART 20261203T150000 · DTEND 20261203T170000 없음",
                   "DTSTART;TZID=Asia/Seoul:20261203T150000" in body
                   and "20261203T170000" not in body))

    m = tools.call_tool("extract_deadlines", {"text": TIME_SENT_END_MEETING_TEXT, "base_date": BASE})
    m_ev = next((e for e in m.get("events") or [] if e["when"].startswith("2026-12-05")), None)
    checks.append(("v1.12-7: '설명회 12/5 10:00. 참석 신청 마감' — '설명회' 10:00 그대로(마감 문구 미부착)",
                   bool(m_ev) and m_ev["label"] == "설명회" and m_ev["when"] == "2026-12-05 10:00"))

    d = tools.call_tool("extract_deadlines", {"text": DOTTED_DATE_SENT_TEXT, "base_date": BASE})
    d_deadline = find_event(d, "마감")
    checks.append(("v1.12-7: 날짜 표기 마침표('2026. 12. 1.')는 문장 끝이 아님 — 마감 이름 '신청 마감' 그대로",
                   bool(d_deadline) and d_deadline["label"] == "신청 마감"
                   and d_deadline["when"] == "2026-12-10"))
    checks.append(("v1.12-7: 기존 샘플 지문 불변(de8f9815·e75101bb·1b6a549b·1bc4ea0e·00f09493)",
                   {sid: util.short_fp(tools.run_all({"text": read(fname), "base_date": BASE})["fingerprint"])
                    for sid, fname, _l in SAMPLES}
                   == {"s1": "de8f9815", "s2": "e75101bb", "s3": "1b6a549b",
                       "s4": "1bc4ea0e", "s5": "00f09493"}))
    return checks


def api_v17_smoke() -> dict:
    """샘플 API(수정본 적용 여부)와 청크 끝 개행이 LF인 chunked 본문 처리."""
    import socket

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    out = {"sample1_revised": None, "sample1_label": "", "sample4_revised": None,
           "lf_status": 0, "lf_tools": 0}
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sample?n=1&revised=1", timeout=10) as r:
            one = json.load(r)
        out["sample1_revised"] = one.get("revised")
        out["sample1_label"] = one.get("label") or ""
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sample?n=4&revised=1", timeout=10) as r:
            four = json.load(r)
        out["sample4_revised"] = four.get("revised")

        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}).encode("utf-8")
        halves = [body[:len(body) // 2], body[len(body) // 2:]]
        chunked = b"".join(f"{len(c):X}\n".encode() + c + b"\n" for c in halves) + b"0\n\n"
        sock = socket.create_connection(("127.0.0.1", port), timeout=15)
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            b"Accept: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" + chunked
        )
        data = b""
        while True:
            part = sock.recv(65536)
            if not part:
                break
            data += part
        sock.close()
        head, _, rest = data.partition(b"\r\n\r\n")
        out["lf_status"] = int(head.split(b" ")[1]) if head.startswith(b"HTTP/") else 0
        try:
            out["lf_tools"] = len(json.loads(rest.decode("utf-8")).get("result", {}).get("tools", []))
        except (UnicodeDecodeError, json.JSONDecodeError):
            out["lf_tools"] = 0
    finally:
        httpd.shutdown()
        httpd.server_close()
    return out


def defense_smoke() -> dict:
    """1MB 넘는 본문을 보내면 413으로 거절하고 서버가 살아 있는지."""
    import socket

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    status, alive = 0, False
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        s.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            b"Content-Length: 2000000\r\n\r\n"
        )
        first = s.recv(4096).decode("utf-8", errors="replace")
        status = int(first.split(" ")[1]) if first.startswith("HTTP/") else 0
        s.close()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            alive = json.load(r).get("ok") is True
    finally:
        httpd.shutdown()
        httpd.server_close()
    return {"status": status, "alive": alive}


def sigterm_smoke() -> dict:
    """SIGTERM을 보냈을 때 serve_forever 교착 없이 끝나는지(실제 프로세스)."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "chaenggim.server", "--http", "--port", str(port)],
        cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    ok_health = False
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as r:
                ok_health = json.load(r).get("ok") is True
            break
        except Exception:  # noqa: BLE001 - 아직 뜨지 않았을 수 있다
            time.sleep(0.1)
    started = time.time()
    proc.terminate()
    try:
        proc.wait(timeout=5)
        exited, seconds = True, time.time() - started
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        exited, seconds = False, time.time() - started
    return {"exited": exited and ok_health, "seconds": seconds}


def _free_port() -> int:
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def run_sample(sid: str, fname: str):
    text = read(fname)
    results = [tools.run_all({"text": text, "base_date": BASE}) for _ in range(RUNS)]
    fps = {r["fingerprint"] for r in results}
    ics_hashes = {hashlib.sha256(r["ics"].encode("utf-8")).hexdigest() for r in results}
    result = results[0]
    checks = CHECKERS[sid](result)
    return {
        "id": sid,
        "file": fname,
        "result": result,
        "runs": RUNS,
        "fingerprints": sorted(fps),
        "ics_hashes": sorted(ics_hashes),
        "identical": len(fps) == 1 and len(ics_hashes) == 1,
        "checks": checks,
    }


def validate_ics(ics: str) -> dict:
    raw = ics.split("\r\n")
    unfolded, over = [], 0
    for line in raw:
        if len(line.encode("utf-8")) > 75:
            over += 1
        if line.startswith(" ") and unfolded:
            unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    events = complete = 0
    props: set[str] = set()
    for line in unfolded:
        if line == "BEGIN:VEVENT":
            events += 1
            props = set()
        elif line == "END:VEVENT":
            if {"UID", "DTSTAMP", "DTSTART", "SUMMARY"} <= props:
                complete += 1
        else:
            props.add(line.split(":", 1)[0].split(";", 1)[0])
    return {
        "events": events,
        "complete": complete,
        "fold_ok": over == 0,
        "crlf": "\r\nBEGIN:VEVENT" in ics and ics.endswith("END:VCALENDAR\r\n"),
    }


def _jsonrpc_post(port: int, payload: dict) -> dict:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/mcp",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def http_smoke() -> dict:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    text = read(SAMPLES[0][1])
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as r:
            health = json.load(r)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/analyze",
            data=json.dumps({"text": text, "base_date": BASE}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            analysis = json.load(r)
        tlist = _jsonrpc_post(port, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        diff_call = _jsonrpc_post(port, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "diff_notices",
                       "arguments": {"old_text": read(SAMPLES[3][1]), "new_text": DIFF_NEW, "base_date": BASE}},
        })
    finally:
        httpd.shutdown()
    return {
        "health_ok": bool(health.get("ok")),
        "analyze_ok": bool(analysis.get("ok")),
        "fingerprint": analysis.get("fingerprint"),
        "tools": len(tlist.get("result", {}).get("tools", [])),
        "diff_ok": bool(diff_call.get("result", {}).get("structuredContent", {}).get("ok")),
    }


def mcp_smoke() -> dict:
    text = read(SAMPLES[0][1])
    proc = subprocess.Popen(
        [sys.executable, "-m", "chaenggim.server"],
        cwd=HERE,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin and proc.stdout
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "parse_notice", "arguments": {"text": text, "base_date": BASE}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
         "params": {"name": "no_such_tool", "arguments": {}}},
    ]
    out_lines = []
    try:
        for m in msgs:
            proc.stdin.write(json.dumps(m, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        proc.stdin.close()
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            out_lines.append(json.loads(line))
            if len(out_lines) >= 4:
                break
    finally:
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass

    by_id = {m.get("id"): m for m in out_lines}
    direct = tools.call_tool("parse_notice", {"text": text, "base_date": BASE})
    init_ok = by_id.get(1, {}).get("result", {}).get("serverInfo", {}).get("name") == "chaenggim"
    tools_listed = [t["name"] for t in by_id.get(2, {}).get("result", {}).get("tools", [])]
    call_ok = by_id.get(3, {}).get("result", {}).get("isError") is False
    fp_match = (
        by_id.get(3, {}).get("result", {}).get("structuredContent", {}).get("fingerprint")
        == direct.get("fingerprint")
    )
    err_ok = by_id.get(4, {}).get("result", {}).get("isError") is True
    return {
        "init_ok": init_ok,
        "tools": tools_listed,
        "call_ok": call_ok,
        "fp_match": fp_match,
        "unknown_tool_error": err_ok,
        "count": len(out_lines),
    }


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    rows = []
    lines = [
        "# 챙김 프로토타입 로컬 검증 결과",
        "",
        f"- 버전: {__version__}",
        f"- 기준일(base_date): {BASE}",
        f"- 재실행: 시나리오마다 {RUNS}회",
        "- 검증일: 실행 시각과 무관하게 결과가 같도록 모든 판정은 파일 내용 기준",
        "",
    ]
    all_ok = True
    detail: list[str] = []
    for sid, fname, label in SAMPLES:
        s = run_sample(sid, fname)
        r = s["result"]
        passed = sum(1 for _, ok in s["checks"] if ok)
        total = len(s["checks"])
        all_ok &= s["identical"] and passed == total
        rows.append((sid, label, util.short_fp(r["fingerprint"]), len(r["events"]), r["stats"]["hard_deadlines"],
                     r["checklist"]["total"], f"{passed}/{total}", s["identical"]))

        with open(os.path.join(OUT, f"{sid}_summary.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "sample": label,
                    "base_date": BASE,
                    "fingerprint": r["fingerprint"],
                    "tool_fingerprints": r["tool_fingerprints"],
                    "document": r["document"],
                    "stats": r["stats"],
                    "events": [
                        {k: e[k] for k in ("d_day", "start", "end", "start_time", "end_time", "label", "kind_label", "is_deadline")}
                        for e in r["events"]
                    ],
                    "checklist": [
                        {k: it[k] for k in ("id", "label", "category", "required", "due", "due_time", "d_day")}
                        for it in r["checklist"]["items"]
                    ],
                    "warnings": r["warnings"],
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
        with open(os.path.join(OUT, f"{sid}.ics"), "w", encoding="utf-8", newline="") as f:
            f.write(r["ics"])
        with open(os.path.join(OUT, f"{sid}_kakao.txt"), "w", encoding="utf-8") as f:
            f.write(r["kakao_text"] + "\n")

        ics_check = validate_ics(r["ics"])
        ics_ok = (
            ics_check["events"] == len(r["events"])
            and ics_check["complete"] == ics_check["events"]
            and ics_check["fold_ok"]
            and ics_check["crlf"]
        )
        all_ok &= ics_ok
        ics_lines = ["", "ICS 검사", ""]
        ics_lines += [
            f"| 항목 | 값 |",
            "| --- | --- |",
            f"| VEVENT 수 = 일정 수 | {ics_check['events']} / {len(r['events'])} {'✅' if ics_check['events'] == len(r['events']) else '❌'} |",
            f"| 필수 속성(UID·DTSTAMP·DTSTART·SUMMARY) | {ics_check['complete']}건 {'✅' if ics_check['complete'] == ics_check['events'] else '❌'} |",
            f"| 75옥텟 폴딩 | {'✅' if ics_check['fold_ok'] else '❌'} |",
            f"| CRLF·VCALENDAR 종료 | {'✅' if ics_check['crlf'] else '❌'} |",
        ]

        detail += [f"## {sid} — {label}", "", "| 검증 항목 | 결과 |", "| --- | --- |"]
        for desc, ok in s["checks"]:
            detail.append(f"| {desc} | {'✅' if ok else '❌'} |")
        detail += [
            "",
            f"- 지문(5회 동일): `{util.short_fp(r['fingerprint'])}` · 재실행 일치: {'예' if s['identical'] else '아니오'}",
            f"- ICS SHA-256(5회 동일): `{s['ics_hashes'][0][:16]}…`",
            f"- 일정 {len(r['events'])}건 · 마감 {r['stats']['hard_deadlines']}건 · 체크리스트 {r['checklist']['total']}건",
            "",
        ]
        detail += ics_lines

    smoke = mcp_smoke()
    all_ok &= all([smoke["init_ok"], smoke["call_ok"], smoke["fp_match"], smoke["unknown_tool_error"]])
    web = http_smoke()
    all_ok &= web["health_ok"] and web["analyze_ok"] and web["tools"] == EXPECTED_TOOLS and web["diff_ok"]

    extra, size_rows = extra_checks()
    extra_passed = sum(1 for _, ok in extra if ok)
    all_ok &= extra_passed == len(extra)

    v13 = v13_checks()
    v13_passed = sum(1 for _, ok in v13 if ok)
    all_ok &= v13_passed == len(v13)

    v15 = v15_checks()
    v15_passed = sum(1 for _, ok in v15 if ok)
    all_ok &= v15_passed == len(v15)

    v16 = v16_checks()
    v16_passed = sum(1 for _, ok in v16 if ok)
    all_ok &= v16_passed == len(v16)

    v17 = v17_checks()
    v17_passed = sum(1 for _, ok in v17 if ok)
    all_ok &= v17_passed == len(v17)

    v18 = v18_checks()
    v18_passed = sum(1 for _, ok in v18 if ok)
    all_ok &= v18_passed == len(v18)

    v19 = v19_checks()
    v19_passed = sum(1 for _, ok in v19 if ok)
    all_ok &= v19_passed == len(v19)

    v110 = v110_checks()
    v110_passed = sum(1 for _, ok in v110 if ok)
    all_ok &= v110_passed == len(v110)

    v111 = v111_checks()
    v111_passed = sum(1 for _, ok in v111 if ok)
    all_ok &= v111_passed == len(v111)

    v112 = v112_checks()
    v112_passed = sum(1 for _, ok in v112 if ok)
    all_ok &= v112_passed == len(v112)

    v112b = v112b_checks()
    v112b_passed = sum(1 for _, ok in v112b if ok)
    all_ok &= v112b_passed == len(v112b)

    lines = lines[:6] + [
        "",
        "## 요약",
        "",
        "| 시나리오 | 문서 | 지문 | 일정 | 마감 | 체크리스트 | 기대값 대조 | 5회 동일 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ] + [
        f"| {sid} | {label} | `{fp}` | {ev} | {hd} | {cl} | {chk} | {'✅' if ident else '❌'} |"
        for sid, label, fp, ev, hd, cl, chk, ident in rows
    ] + detail + [
        "",
        "## v1.2 신규 기능 검증(문장 인식·diff_notices·응답 경량화)",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in extra] + [
        "",
        f"## v1.3 버그 수정 6건 · 신규 기능 5건 검증 ({v13_passed}/{len(v13)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v13] + [
        "",
        f"## v1.5 버그·구조 개선 8건 · 신규 기능 2건 검증 ({v15_passed}/{len(v15)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v15] + [
        "",
        f"## v1.6 백엔드 보완 5건 · 반복 일정(RRULE) · 웹UI/API · 보안 문구 검증 ({v16_passed}/{len(v16)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v16] + [
        "",
        f"## v1.7 기간 있는 반복(UNTIL)·풀어 쓴 요일·부정 문구 제외·diff 요일 변경·디테일 3건 검증 ({v17_passed}/{len(v17)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v17] + [
        "",
        f"## v1.8 반복 일정 4건 정밀 수정(UNTIL UTC·'매주' 앞 이름·'~까지' 반복·괄호 안 '없음') 검증 ({v18_passed}/{len(v18)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v18] + [
        "",
        f"## v1.9 한 줄 문서 문장형 마감·준비물 파싱 · 반복 마지막 회차(last) 검증 ({v19_passed}/{len(v19)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v19] + [
        "",
        f"## v1.10 '마감 마감' 중복 제거 · '신청 마감' 문맥 이름 보완 검증 ({v110_passed}/{len(v110)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v110] + [
        "",
        f"## v1.11 경계사례 4건(글머리표 문맥·'마감재'·같은 줄 앞문장·단독 한 줄 마감) 검증 ({v111_passed}/{len(v111)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v111] + [
        "",
        f"## v1.12 마감 이름 문맥(같은 줄 앞문장·쉼표 목록·'※' 참고 줄·'○○' 기관) 검증 ({v112_passed}/{len(v112)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v112] + [
        "",
        f"## v1.12 보완 시각 뒤 마침표('HH:MM.') 문장 분리 · 날짜 표기 보호 검증 ({v112b_passed}/{len(v112b)})",
        "",
        "| 검증 항목 | 결과 |",
        "| --- | --- |",
    ] + [f"| {desc} | {'✅' if ok else '❌'} |" for desc, ok in v112b] + [
        "",
        "## 도구 응답 길이(에이전트에게 돌아가는 JSON, 글자 수)",
        "",
        "| 샘플 | " + " | ".join(TOOL_NAMES) + " |",
        "| --- | " + " | ".join("---" for _ in TOOL_NAMES) + " |",
    ] + [
        f"| {sid} | " + " | ".join(f"{sizes[n]:,}" for n in TOOL_NAMES) + " |"
        for sid, sizes in size_rows
    ] + [
        "",
        f"- 상한: 도구 1회당 {SIZE_LIMIT:,}자·diff_notices {DIFF_SIZE_LIMIT:,}자 (v1.1은 최대 6,992자로 중간 잘림 발생)",
        "",
        "## MCP 프로토콜 stdio 왕복",
        "",
        f"- initialize → serverInfo.name = chaenggim: {'✅' if smoke['init_ok'] else '❌'}",
        f"- tools/list → {', '.join(smoke['tools'])} ({'✅ %d종' % EXPECTED_TOOLS if len(smoke['tools']) == EXPECTED_TOOLS else '❌'})",
        f"- tools/call parse_notice → isError=false: {'✅' if smoke['call_ok'] else '❌'}",
        f"- 같은 입력의 지문이 직접 호출과 동일: {'✅' if smoke['fp_match'] else '❌'}",
        f"- 없는 도구 호출 → isError=true(죽지 않음): {'✅' if smoke['unknown_tool_error'] else '❌'}",
        "",
        "## HTTP 운영 엔드포인트(빌더 배포 형상) 왕복",
        "",
        f"- GET /health → ok=true: {'✅' if web['health_ok'] else '❌'}",
        f"- POST /mcp tools/list → 도구 {web['tools']}종: {'✅' if web['tools'] == EXPECTED_TOOLS else '❌'}",
        f"- POST /mcp tools/call diff_notices → ok=true: {'✅' if web['diff_ok'] else '❌'}",
        f"- POST /api/analyze → ok=true, 지문 `{str(web['fingerprint']).split(':')[-1][:8]}`: {'✅' if web['analyze_ok'] else '❌'}",
        "",
        "## 파일",
        "",
        "- `out/s1_summary.json` … 시나리오별 핵심 출력(일정·체크리스트·지문)",
        "- `out/s1.ics` … 캘린더 파일 원본(바이트 동일성 검증 대상)",
        "- `out/s1_kakao.txt` … 카톡 붙여넣기용 요약",
        "",
        f"**전체 판정: {'통과' if all_ok else '실패 항목 있음'}**",
        "",
    ]
    with open(os.path.join(OUT, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print("\n".join(lines))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
