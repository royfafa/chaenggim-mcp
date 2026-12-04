"""MCP 도구 4종: parse_notice · extract_deadlines · build_checklist · export_ics_calendar.

모든 도구는 순수 함수다(입력만으로 결과가 결정된다). 오류는 예외 대신
{"ok": false, "error": {...}} 로 돌려주어, 운영 엔드포인트가 절대 죽지 않게 한다.
"""

from __future__ import annotations

import copy
import datetime as dt

from . import __version__
from . import checklist as cl
from . import dates as D
from . import extract
from . import ics as ics_mod
from . import util

DEFAULT_BASE_NOTE = "base_date를 넘기지 않아 서버 기준 오늘 날짜를 사용했습니다(재현성을 위해 base_date 명시 권장)"


def _error(code: str, message: str) -> dict:
    return {"ok": False, "tool": None, "error": {"code": code, "message": message}}


def _base(args: dict) -> tuple[str, str]:
    raw = args.get("base_date")
    if raw:
        try:
            return dt.date.fromisoformat(str(raw)).isoformat(), "input"
        except ValueError:
            raise ValueError("base_date는 YYYY-MM-DD 형식이어야 합니다")
    return dt.date.today().isoformat(), "default_today"


def _finish(tool: str, body: dict, base_date: str, base_source: str) -> dict:
    body = dict(body)
    body["tool"] = tool
    body["version"] = __version__
    body["base_date"] = base_date
    body["base_date_source"] = base_source
    fp = util.fingerprint(body)
    body["fingerprint"] = fp
    result = {"ok": True}
    result.update(body)
    if base_source == "default_today":
        result.setdefault("warnings", []).append(DEFAULT_BASE_NOTE)
    return result


def _run_analysis(args: dict) -> tuple[dict, str, str]:
    base_date, base_source = _base(args)
    analysis = args.get("analysis")
    if isinstance(analysis, dict) and analysis.get("document") and analysis.get("deadlines") is not None:
        a = copy.deepcopy(analysis)
        a["base_date"] = base_date
        return a, base_date, base_source
    text = args.get("text")
    if not isinstance(text, str) or len(text.strip()) < 20:
        raise ValueError("text(안내문 원문)가 필요합니다. 최소 20자 이상이어야 합니다")
    a = extract.analyze(text, base_date, str(args.get("title_hint") or ""))
    return a, base_date, base_source


def parse_notice(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e))
    body = {
        "document": a["document"],
        "stats": a["stats"],
        "warnings": a["warnings"],
    }
    return _finish("parse_notice", body, base_date, src)


def extract_deadlines(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e))
    base = dt.date.fromisoformat(base_date)
    events = copy.deepcopy(a["deadlines"])
    for ev in events:
        anchor = ev["end"] if ev["is_deadline"] else ev["start"]
        dd = D.d_day(base, anchor)
        ev["d_day"] = dd["label"]
        ev["days_left"] = dd["days"]
        ev["d_day_from"] = anchor
        ev["past"] = dd["days"] < 0
        ev["urgent"] = dd["urgent"]
    deadlines = [e for e in events if e["is_deadline"]]
    next_deadline = deadlines[0] if deadlines else (events[0] if events else None)
    body = {
        "events": events,
        "deadlines": deadlines,
        "next": next_deadline,
        "counts": {
            "total": len(events),
            "hard": len(deadlines),
            "past": sum(1 for e in events if e["past"]),
        },
        "warnings": a["warnings"],
    }
    return _finish("extract_deadlines", body, base_date, src)


def build_checklist(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e))
    result = cl.build(a, base_date)
    body = {
        "document_title": a["document"]["title"],
        "checklist": result,
        "warnings": a["warnings"],
    }
    return _finish("build_checklist", body, base_date, src)


def export_ics_calendar(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e))
    if not a["deadlines"]:
        return {
            "ok": False,
            "tool": "export_ics_calendar",
            "error": {
                "code": "no_events",
                "message": "내보낼 일정이 없습니다. 원문의 날짜 표기를 확인해 주세요.",
            },
            "warnings": a["warnings"],
        }
    fp = util.fingerprint({"document": a["document"], "deadlines": a["deadlines"], "base_date": base_date})
    result = ics_mod.build(
        a, fp, base_date, str(args.get("calendar_name") or "챙김 일정")
    )
    body = {
        "ics": result["ics"],
        "google_links": result["google_links"],
        "kakao_text": result["kakao_text"],
        "event_count": result["event_count"],
        "filename_hint": result["filename_hint"],
        "calendar_fingerprint": fp,
        "warnings": a["warnings"],
    }
    return _finish("export_ics_calendar", body, base_date, src)


def run_all(args: dict) -> dict:
    """에이전트/데모 화면용 묶음 실행(내부 합성 도구). 세 도구를 순서대로 호출한 결과를 합친다."""
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e))
    parsed = parse_notice({"analysis": a, "base_date": base_date})
    deadlines = extract_deadlines({"analysis": a, "base_date": base_date})
    check = build_checklist({"analysis": a, "base_date": base_date})
    export = export_ics_calendar({"analysis": a, "base_date": base_date})
    body = {
        "document": parsed.get("document"),
        "stats": parsed.get("stats"),
        "events": deadlines.get("events"),
        "deadlines": deadlines.get("deadlines"),
        "next": deadlines.get("next"),
        "checklist": check.get("checklist"),
        "items": a["items"],
        "costs": a["costs"],
        "benefits": a["benefits"],
        "eligibility": a["eligibility"],
        "cautions": a["cautions"],
        "contacts": a["contacts"],
        "ics": export.get("ics"),
        "google_links": export.get("google_links"),
        "kakao_text": export.get("kakao_text"),
        "filename_hint": export.get("filename_hint"),
        "warnings": a["warnings"],
        "tool_fingerprints": {
            "parse_notice": parsed.get("fingerprint"),
            "extract_deadlines": deadlines.get("fingerprint"),
            "build_checklist": check.get("fingerprint"),
            "export_ics_calendar": export.get("fingerprint"),
        },
    }
    return _finish("run_all", body, base_date, src)


# ---------------------------------------------------------------------------
# MCP tools/list 메타데이터
# ---------------------------------------------------------------------------

_TEXT_PROP = {
    "type": "string",
    "description": (
        "안내문·공고문 원문(텍스트). 유치원·어린이집 알림장(키즈노트), "
        "초등학교 가정통신문(e알리미·하이클래스)도 그대로 넣으면 됩니다. "
        "PDF/이미지는 텍스트로 변환해 넣습니다."
    ),
}
_BASE_PROP = {
    "type": "string",
    "description": "D-day 계산 기준일 YYYY-MM-DD. 같은 입력이면 같은 결과가 나오도록 명시합니다.",
    "examples": ["2026-12-01"],
}

TOOLS = [
    {
        "name": "parse_notice",
        "title": "안내문 구조 해석",
        "description": (
            "한국어 안내문·공고문을 넣으면 문서 유형, 제목, 발신처, 대상, 핵심 요약, "
            "그리고 감지된 일정·항목 개수를 구조화 JSON으로 돌려줍니다. "
            "유치원·어린이집 알림장, 초등학교 가정통신문, 공모전 요강, 지원사업 공고, "
            "아파트 관리공고를 구분합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "title_hint": {"type": "string", "description": "제목을 직접 지정할 때 사용"},
            },
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "extract_deadlines",
        "title": "일정·마감 추출",
        "description": (
            "문서의 모든 날짜를 ISO 8601로 정규화하고, 일정 이름·종류(신청/제출/납부/발표/행사)와 "
            "D-day를 붙여 돌려줍니다. 같은 줄의 '기간(~, 부터·까지)'은 하나의 일정으로 묶고, "
            "문서에 적힌 요일이 실제 요일과 다르면 경고를 남깁니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {
                    "type": "object",
                    "description": "parse_notice 결과를 그대로 넘기면 재해석 없이 이어서 처리합니다(선택)",
                },
            },
            "anyOf": [{"required": ["text"]}, {"required": ["analysis"]}],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "build_checklist",
        "title": "체크리스트 생성",
        "description": (
            "일정·준비물·제출서류·납부를 '무엇을 언제까지' 순서로 정렬한 체크리스트로 만듭니다. "
            "서류는 제출 마감에, 준비물은 행사일에, 납부는 납부 기한에 자동으로 기한을 붙입니다. "
            "스쿨뱅킹·자동이체·CMS 출금은 '출금일 전 계좌 잔액 확인', 계좌이체·현금은 "
            "'입금 후 확인증 보관'으로 안내합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {"type": "object", "description": "앞 도구의 결과(선택)"},
            },
            "anyOf": [{"required": ["text"]}, {"required": ["analysis"]}],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "export_ics_calendar",
        "title": "캘린더(.ics)·카톡 요약 내보내기",
        "description": (
            "추출한 일정을 캘린더 파일(ICS)로 만들고, 구글 캘린더에 바로 담는 링크와 "
            "카카오톡에 붙여넣을 요약 문구를 함께 돌려줍니다. 여러 날 기간 일정은 "
            "시작일부터 마지막 날까지 걸치게 담깁니다. 같은 입력이면 ICS 바이트까지 동일합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {"type": "object", "description": "앞 도구의 결과(선택)"},
                "calendar_name": {"type": "string", "description": "캘린더 이름", "default": "챙김 일정"},
            },
            "anyOf": [{"required": ["text"]}, {"required": ["analysis"]}],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
]

HANDLERS = {
    "parse_notice": parse_notice,
    "extract_deadlines": extract_deadlines,
    "build_checklist": build_checklist,
    "export_ics_calendar": export_ics_calendar,
}


def call_tool(name: str, args: dict | None) -> dict:
    handler = HANDLERS.get(name)
    if handler is None:
        return _error("unknown_tool", f"알 수 없는 도구입니다: {name}")
    try:
        return handler(args or {})
    except Exception as e:  # noqa: BLE001 - 엔드포인트는 어떤 경우에도 응답해야 한다
        return _error("internal_error", f"{type(e).__name__}: {e}")
