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
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from chaenggim import __version__, agent, tools, util  # noqa: E402
from chaenggim import server as srv  # noqa: E402

BASE = "2026-12-01"
RUNS = 5
OUT = os.path.join(HERE, "out")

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

TOOL_NAMES = ["parse_notice", "extract_deadlines", "build_checklist", "export_ics_calendar"]
SIZE_LIMIT = 2000
DIFF_SIZE_LIMIT = 1200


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
    all_ok &= web["health_ok"] and web["analyze_ok"] and web["tools"] == 5 and web["diff_ok"]

    extra, size_rows = extra_checks()
    extra_passed = sum(1 for _, ok in extra if ok)
    all_ok &= extra_passed == len(extra)

    lines = lines[:6] + [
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
        f"- tools/list → {', '.join(smoke['tools'])} ({'✅ 5종' if len(smoke['tools']) == 5 else '❌'})",
        f"- tools/call parse_notice → isError=false: {'✅' if smoke['call_ok'] else '❌'}",
        f"- 같은 입력의 지문이 직접 호출과 동일: {'✅' if smoke['fp_match'] else '❌'}",
        f"- 없는 도구 호출 → isError=true(죽지 않음): {'✅' if smoke['unknown_tool_error'] else '❌'}",
        "",
        "## HTTP 운영 엔드포인트(빌더 배포 형상) 왕복",
        "",
        f"- GET /health → ok=true: {'✅' if web['health_ok'] else '❌'}",
        f"- POST /mcp tools/list → 도구 {web['tools']}종: {'✅' if web['tools'] == 5 else '❌'}",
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
