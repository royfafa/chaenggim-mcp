"""MCP 도구 5종: parse_notice · extract_deadlines · build_checklist · export_ics_calendar · diff_notices.

모든 도구는 순수 함수다(입력만으로 결과가 결정된다). 오류는 예외 대신
{"ok": false, "error": {...}} 로 돌려주어, 운영 엔드포인트가 절대 죽지 않게 한다.

v1.2 응답 원칙
- 에이전트에게 돌아가는 도구 응답은 '핵심만' 담는다(일정·체크리스트·캘린더 링크·지문).
  근거 인용문·중복 목록처럼 길어지기만 하는 필드는 빼서, 빌더 Playground에서 응답이
  중간에 잘리지 않게 한다. 전체 상세는 run_all(시연 화면·테스트)에서 그대로 쓴다.
"""

from __future__ import annotations

import copy
import datetime as dt

from . import __version__
from . import checklist as cl
from . import dates as D
from . import diff as diff_mod
from . import extract
from . import ics as ics_mod
from . import util

DEFAULT_BASE_NOTE = "base_date를 넘기지 않아 서버 기준 오늘 날짜를 사용했습니다(재현성을 위해 base_date 명시 권장)"
CHECK_LABEL_MAX = 50
MAX_TOOL_CHARS = 2000


def _error(code: str, message: str, tool: str | None = None) -> dict:
    return {"ok": False, "tool": tool, "error": {"code": code, "message": message}}


def _base(args: dict) -> tuple[str, str]:
    raw = args.get("base_date")
    if raw:
        try:
            return dt.date.fromisoformat(str(raw)).isoformat(), "input"
        except ValueError:
            raise ValueError("base_date는 YYYY-MM-DD 형식이어야 합니다")
    return dt.date.today().isoformat(), "default_today"


def _core(a: dict, base_date: str) -> dict:
    """지문(fingerprint)의 기준. 표시 형식이 바뀌어도 같은 입력이면 같은 값이 나오게 한다."""
    return {
        "base_date": base_date,
        "document": a["document"],
        "events": a["deadlines"],
        "items": a["items"],
    }


def _finish(tool: str, body: dict, base_date: str, base_source: str, a: dict | None = None) -> dict:
    body = dict(body)
    body["tool"] = tool
    body["version"] = __version__
    body["base_date"] = base_date
    body["base_date_source"] = base_source
    fp = util.fingerprint(_core(a, base_date) if a is not None else body)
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


# ---------------------------------------------------------------------------
# 내부 상세 결과(테스트·데모 화면용 run_all)
# ---------------------------------------------------------------------------

def _full_parse(a: dict, base_date: str, src: str) -> dict:
    body = {
        "document": a["document"],
        "stats": a["stats"],
        "warnings": a["warnings"],
    }
    return _finish("parse_notice", body, base_date, src, a)


def _full_deadlines(a: dict, base_date: str, src: str) -> dict:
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
    return _finish("extract_deadlines", body, base_date, src, a)


def _full_checklist(a: dict, base_date: str, src: str) -> dict:
    result = cl.build(a, base_date)
    body = {
        "document_title": a["document"]["title"],
        "checklist": result,
        "warnings": a["warnings"],
    }
    return _finish("build_checklist", body, base_date, src, a)


def _full_export(a: dict, base_date: str, src: str, calendar_name: str, mode: str = "full") -> dict:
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
    result = ics_mod.build(a, fp, base_date, calendar_name, mode=mode)
    body = {
        "ics": result["ics"],
        "google_links": result["google_links"],
        "kakao_text": result["kakao_text"],
        "event_count": result["event_count"],
        "filename_hint": result["filename_hint"],
        "calendar_fingerprint": fp,
        "warnings": a["warnings"],
    }
    return _finish("export_ics_calendar", body, base_date, src, a)


# ---------------------------------------------------------------------------
# MCP 도구(에이전트에게 돌아가는 경량 응답)
# ---------------------------------------------------------------------------

def parse_notice(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "parse_notice")
    doc = a["document"]
    body = {
        "document": {
            "title": doc["title"],
            "type": doc["doc_type_label"],
            "issuer": doc["issuer"],
            "audience": doc["audience"],
            "venue": doc["venue"],
            "summary": doc["summary"],
        },
        "stats": a["stats"],
        "warnings": a["warnings"],
    }
    return _compact(_finish("parse_notice", body, base_date, src, a))


def extract_deadlines(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "extract_deadlines")
    full = _full_deadlines(a, base_date, src)
    events = []
    for ev in full["events"]:
        row = {"id": ev["id"], "label": ev["label"], "kind": ev["kind_label"], "when": util.when_text(ev)}
        row["d_day"] = ev["d_day"]
        if ev["is_deadline"]:
            row["deadline"] = True
        if ev["past"]:
            row["past"] = True
        events.append(row)
    nxt = full["next"]
    body = {
        "count": full["counts"]["total"],
        "deadline_count": full["counts"]["hard"],
        "events": events,
        "next": (
            {"id": nxt["id"], "label": nxt["label"], "d_day": nxt["d_day"], "when": util.when_text(nxt)}
            if nxt
            else None
        ),
        "warnings": full["warnings"],
    }
    return _compact(_finish("extract_deadlines", body, base_date, src, a))


def build_checklist(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "build_checklist")
    full = _full_checklist(a, base_date, src)
    rows = []
    for it in full["checklist"]["items"]:
        label = it["label"]
        if it["category"] == "확인" and label.startswith("확인: "):
            label = label[4:]
        label = label[:CHECK_LABEL_MAX]
        row = {"item": label, "cat": it["category"]}
        if it["due"]:
            due = it["due"][5:].replace("-", "/")
            row["due"] = due + (f" {it['due_time']}" if it["due_time"] else "")
        if it["d_day"]:
            row["d_day"] = it["d_day"]
        if it["required"]:
            row["required"] = True
        if it["note"] and it["category"] == "납부":
            row["note"] = it["note"]
        rows.append(row)
    body = {
        "total": full["checklist"]["total"],
        "counts": full["checklist"]["counts"],
        "items": rows,
        "warnings": full["warnings"],
    }
    return _compact(_finish("build_checklist", body, base_date, src, a))


def export_ics_calendar(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "export_ics_calendar")
    ics_mode = str(args.get("ics") or "none").lower()
    if ics_mode not in ("none", "compact", "full"):
        return _error("invalid_input", "ics는 none·compact·full 중 하나입니다", "export_ics_calendar")
    full = _full_export(a, base_date, src, str(args.get("calendar_name") or "챙김 일정"), mode="full")
    if not full.get("ok"):
        return full
    calendar = _full_export(a, base_date, src, str(args.get("calendar_name") or "챙김 일정"), mode="compact")
    links = [g["url"] for g in full["google_links"]] if args.get("links", True) else []
    body = {
        "event_count": full["event_count"],
        "filename": full["filename_hint"],
        "google_links": links,
        "kakao_text": full["kakao_text"] if args.get("kakao", True) else "",
        "calendar_fingerprint": full["calendar_fingerprint"],
    }
    if ics_mode == "compact":
        body["ics"] = calendar["ics"]
    elif ics_mode == "full":
        body["ics"] = full["ics"]
    else:
        body["ics_hint"] = '캘린더 파일 원문이 필요하면 ics:"compact" 로 다시 호출하세요'
    body["warnings"] = full["warnings"]
    return _compact(_finish("export_ics_calendar", body, base_date, src, a))


def diff_notices(args: dict) -> dict:
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    try:
        base_date, base_source = _base(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "diff_notices")
    for name, value in (("old_text", old_text), ("new_text", new_text)):
        if not isinstance(value, str) or len(value.strip()) < 20:
            return _error("invalid_input", f"{name}(이전/새 안내문 원문)가 필요합니다. 최소 20자 이상", "diff_notices")
    old_doc = extract.analyze(old_text, base_date, "")
    new_doc = extract.analyze(new_text, base_date, "")
    result = diff_mod.compare(old_doc, new_doc)
    body = {
        "change_count": result["change_count"],
        "summary": result["summary"],
        "events": result["events"],
        "payments": result["payments"],
        "supplies": result["supplies"],
        "documents": result["documents"],
        "titles": result["titles"],
        "warnings": _diff_warnings(result),
    }
    fingerprint = util.fingerprint(
        {"base_date": base_date, "old": _core(old_doc, base_date), "new": _core(new_doc, base_date)}
    )
    out = {"ok": True, "tool": "diff_notices", "version": __version__, "base_date": base_date}
    out.update(body)
    out["fingerprint"] = fingerprint
    if base_source == "default_today":
        out["warnings"].append(DEFAULT_BASE_NOTE)
    return _compact(out)


def _diff_warnings(result: dict) -> list[str]:
    if not result["change_count"]:
        return ["두 문서에서 달라진 일정·납부·준비물·서류를 찾지 못했습니다"]
    return []


def _compact(result: dict) -> dict:
    """응답이 도구 1회 상한(MAX_TOOL_CHARS)을 넘지 않도록 확인한다.

    넘으면 경고를 남기되 결과 자체는 줄이지 않는다(일정·체크리스트를 잘라내면 오히려 오해를 만든다).
    """
    size = len(util.canon(result))
    if size > MAX_TOOL_CHARS:
        result.setdefault("warnings", []).append(
            f"응답이 {size:,}자로 깁니다 — 문서가 길면 일부 항목이 생략될 수 있습니다"
        )
    return result


# ---------------------------------------------------------------------------
# 데모 화면·테스트용 묶음 실행(내부 합성 도구)
# ---------------------------------------------------------------------------

def run_all(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "run_all")
    parsed = _full_parse(a, base_date, src)
    deadlines = _full_deadlines(a, base_date, src)
    check = _full_checklist(a, base_date, src)
    export = _full_export(a, base_date, src, "챙김 일정", mode="full")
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
    return _finish("run_all", body, base_date, src, a)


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
            "문서의 모든 날짜를 ISO 8601로 정규화하고, 일정 이름·종류(신청/제출/납부/변경/발표/행사)와 "
            "D-day를 붙여 돌려줍니다. 각 일정의 시각은 when 한 필드에 담습니다"
            "(예: 2026-12-08 10:00~2026-12-12 18:00). "
            "같은 줄의 '기간(~, 부터·까지)'은 하나의 일정으로 묶고, "
            "문서에 적힌 요일이 실제 요일과 다르면 경고를 남깁니다. "
            "'하원 시간 변경'처럼 신청·제출 글자 없이 변경만 적힌 마감도 마감(deadline: true)으로 표시합니다."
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
            "각 항목은 item(할 일), cat(서류·납부·준비물·복장·일정·확인), due(12/08 16:00 형식), "
            "d_day를 담고, 꼭 해야 하는 항목만 required: true 입니다. "
            "서류는 제출 마감에, 준비물은 행사일에, 납부는 납부 기한에 자동으로 기한을 붙입니다. "
            "스쿨뱅킹·자동이체·CMS 출금은 note에 '출금일 전 계좌 잔액 확인'을 답니다."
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
        "title": "캘린더 링크·카톡 요약 내보내기",
        "description": (
            "추출한 일정으로 구글 캘린더에 바로 담는 링크(google_links), 카카오톡에 붙여넣을 "
            "요약 문구(kakao_text), 캘린더 파일 이름(filename)을 돌려줍니다. "
            "기본 응답에는 ICS 원문을 넣지 않습니다(길어서 도구 응답이 잘리기 때문). "
            "캘린더 파일 원문이 필요하면 ics:\"compact\"(경량) 또는 ics:\"full\"(근거 인용 포함)로 호출하세요. "
            "여러 날 기간 일정은 시작일부터 마지막 날까지 걸치게 담고, 같은 입력이면 ICS 바이트까지 동일합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {"type": "object", "description": "앞 도구의 결과(선택)"},
                "calendar_name": {"type": "string", "description": "캘린더 이름", "default": "챙김 일정"},
                "ics": {
                    "type": "string",
                    "enum": ["none", "compact", "full"],
                    "default": "none",
                    "description": "none=원문 미포함(기본) · compact=경량 ICS · full=근거 인용 포함 ICS",
                },
                "links": {"type": "boolean", "default": True, "description": "구글 캘린더 링크 포함"},
                "kakao": {"type": "boolean", "default": True, "description": "카톡 요약 문구 포함"},
            },
            "anyOf": [{"required": ["text"]}, {"required": ["analysis"]}],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "diff_notices",
        "title": "이전 안내문과 바뀐 점 비교",
        "description": (
            "같은 행사·학급의 이전 안내문(old_text)과 새 안내문(new_text)을 비교해 "
            "일정 추가·삭제·날짜/시간 변경, 납부 금액 변경, 준비물·제출서류 추가·삭제를 "
            "구조화 JSON과 한 줄 요약(summary)으로 돌려줍니다. "
            "'지난번 알림장에서 뭐가 바뀌었어?'처럼 두 문서를 비교할 때 사용하세요. "
            "두 문서 모두 base_date(기본 오늘) 기준으로 해석합니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_text": {"type": "string", "description": "이전 안내문 원문(텍스트)"},
                "new_text": {"type": "string", "description": "새 안내문 원문(텍스트)"},
                "base_date": _BASE_PROP,
            },
            "required": ["old_text", "new_text"],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
]

HANDLERS = {
    "parse_notice": parse_notice,
    "extract_deadlines": extract_deadlines,
    "build_checklist": build_checklist,
    "export_ics_calendar": export_ics_calendar,
    "diff_notices": diff_notices,
}


def call_tool(name: str, args: dict | None) -> dict:
    handler = HANDLERS.get(name)
    if handler is None:
        return _error("unknown_tool", f"알 수 없는 도구입니다: {name}")
    try:
        return handler(args or {})
    except Exception as e:  # noqa: BLE001 - 엔드포인트는 어떤 경우에도 응답해야 한다
        return _error("internal_error", f"{type(e).__name__}: {e}", name)
