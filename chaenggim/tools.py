"""MCP 도구 7종: analyze_notice · parse_notice · extract_deadlines · build_checklist ·
export_ics_calendar · diff_notices · merge_notices.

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
import json
import re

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
# 원문 최소 길이. 다만 '신청 마감: 12/2 17:00'처럼 날짜가 든 한 줄 안내문은 더 짧아도 해석한다(v1.11).
MIN_TEXT_LEN = 20
MIN_TEXT_LEN_WITH_DATE = 5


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


def _text_ok(text) -> bool:
    """원문으로 해석할 만한 입력인가.

    빈 문자열·한두 글자 잡음은 원문이 아니다. 다만 날짜가 들어 있는 한 줄 안내문
    ('신청 마감: 12/2 17:00')은 짧아도 일정이므로 받는다(v1.11).
    """
    if not isinstance(text, str):
        return False
    s = text.strip()
    if len(s) >= MIN_TEXT_LEN:
        return True
    return len(s) >= MIN_TEXT_LEN_WITH_DATE and bool(re.search(r"\d", s))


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


def _declared_item_count(raw: dict) -> int | None:
    """앞 도구 응답이 직접 밝힌 항목 수(stats.items 또는 counts.items)."""
    for key in ("stats", "counts"):
        block = raw.get(key)
        if isinstance(block, dict):
            n = block.get("items")
            if isinstance(n, int):
                return n
    return None


def _run_analysis(args: dict) -> tuple[dict, str, str]:
    """입력에서 해석 결과를 만든다.

    text를 주면 문서를 해석하고, analysis를 주면 앞 도구의 결과를 재사용한다.
    parse_notice처럼 가벼운(일정·항목이 빠진) 응답을 넘기면 있는 필드만으로
    재구성하되, 응답이 밝힌 항목 수보다 실제 항목이 적으면 누락을 경고한다.
    """
    base_date, base_source = _base(args)
    raw_analysis = _as_mapping(args.get("analysis"))
    if raw_analysis is not None:
        a = _normalize_analysis(raw_analysis, base_date)
        if a is not None:
            text = args.get("text")
            has_text = _text_ok(text)
            declared = _declared_item_count(raw_analysis)
            missing = declared is not None and declared > len(a["items"])
            if not a["deadlines"] and not a["items"]:
                if has_text:
                    return extract.analyze(text, base_date, str(args.get("title_hint") or "")), base_date, base_source
                a["warnings"].append(
                    "analysis에 일정·항목 정보가 없습니다 — text를 함께 넘기면 문서를 다시 해석합니다"
                )
            elif missing and has_text:
                return extract.analyze(text, base_date, str(args.get("title_hint") or "")), base_date, base_source
            elif missing:
                a["warnings"].append(
                    f"analysis에 챙길 항목이 {len(a['items'])}개만 담겨 있습니다(원문 기준 {declared}개) — "
                    "준비물·서류 목록이 빠진 경량 응답일 수 있습니다. "
                    "text(원문)를 함께 넘기면 전체 항목으로 다시 해석합니다"
                )
            return a, base_date, base_source
    text = args.get("text")
    if not _text_ok(text):
        raise ValueError("text(안내문 원문) 또는 앞 도구의 analysis 결과가 필요합니다")
    a = extract.analyze(text, base_date, str(args.get("title_hint") or ""))
    return a, base_date, base_source


# ---------------------------------------------------------------------------
# 앞 도구 결과(analysis) 재사용 — 가벼운 응답도 받아 쓸 수 있게 정규화한다
# ---------------------------------------------------------------------------

_WHEN_RE = re.compile(
    r"^(?P<date1>\d{4}-\d{2}-\d{2})(?:\s+(?P<t1>\d{2}:\d{2}))?(?:~(?P<tail>.+))?$"
)
_KIND_BY_LABEL = {v: k for k, v in extract.KIND_LABEL.items()}


def _as_mapping(value) -> dict | None:
    """analysis 인자를 dict로 받는다(JSON 문자열·도구 봉투도 허용)."""
    if isinstance(value, str):
        s = value.strip()
        if not s.startswith("{"):
            return None
        try:
            value = json.loads(s)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, dict):
        return None
    for key in ("analysis", "result", "structuredContent"):
        inner = value.get(key)
        if isinstance(inner, dict) and "document" in inner:
            return inner
    return value


def _parse_when(value: str):
    """'2026-12-08 10:00~2026-12-12 18:00' → (시작일, 종료일, 시작시각, 종료시각)."""
    m = _WHEN_RE.match((value or "").strip())
    if not m:
        return None
    start, st = m.group("date1"), m.group("t1")
    end, et = start, None
    tail = (m.group("tail") or "").strip()
    if tail:
        if re.fullmatch(r"\d{2}:\d{2}", tail):
            et = tail
        else:
            m2 = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?", tail)
            if not m2:
                return None
            end, et = m2.group(1), m2.group(2)
    return start, end, st, et


def _coerce_event(row: dict) -> dict | None:
    if not isinstance(row, dict):
        return None
    label = str(row.get("label") or "").strip()
    if not label:
        return None
    if row.get("start"):
        kind = row.get("kind") if row.get("kind") in extract.KIND_LABEL else "other"
        start, end = str(row["start"]), str(row.get("end") or row["start"])
        st, et = row.get("start_time"), row.get("end_time")
    else:
        parsed = _parse_when(str(row.get("when") or ""))
        if not parsed:
            return None
        start, end, st, et = parsed
        kind = _KIND_BY_LABEL.get(str(row.get("kind") or ""), "other")
    try:
        weekday = D.weekday_of(dt.date.fromisoformat(start))
    except ValueError:
        return None
    is_deadline = bool(row.get("is_deadline", row.get("deadline", kind in ("application", "change", "submission", "payment"))))
    event = {
        "id": row.get("id") or "",
        "label": label,
        "kind": kind,
        "kind_label": extract.KIND_LABEL.get(kind, "일정"),
        "start": start,
        "end": end,
        "start_time": st,
        "end_time": et,
        "all_day": st is None,
        "weekday": weekday,
        "stated_weekday": row.get("stated_weekday"),
        "reserve": bool(row.get("reserve", kind == "reserve")),
        "is_deadline": is_deadline,
        "source": row.get("source") or {"line": None, "quote": ""},
        "assumptions": row.get("assumptions") or [],
    }
    # 반복 일정(RRULE)은 앞 도구 결과를 그대로 이어받을 때도 잃지 않는다.
    if row.get("rrule"):
        event["rrule"] = str(row["rrule"])
        rec = row.get("recurrence")
        if not isinstance(rec, dict):
            rec = {
                "freq": str(row["rrule"]).split(";", 1)[0].replace("FREQ=", ""),
                "interval": 1,
                "days": [],
                "by_month_day": None,
                "text": "반복",
            }
        if not rec.get("until"):
            # 경량 응답은 rrule 문자열만 담으므로 종료일(UNTIL)을 여기서 되살린다.
            m = re.search(r"UNTIL=(\d{8})", str(row["rrule"]))
            if m:
                stamp = m.group(1)
                rec = {**rec, "until": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"}
        if row.get("last") and not rec.get("last"):
            # 경량 응답의 'last'(예: 2027-01-21(목))도 이어받는다(v1.9).
            stamp = str(row["last"])[:10]
            try:
                rec = {**rec, "last": stamp, "last_weekday": D.weekday_of(dt.date.fromisoformat(stamp))}
            except ValueError:
                pass
        event["recurrence"] = rec
    return event


def _coerce_item(row: dict) -> dict | None:
    if not isinstance(row, dict):
        return None
    label = str(row.get("label") or row.get("item") or "").strip()
    if not label:
        return None
    category = str(row.get("category") or row.get("cat") or "확인")
    amount = row.get("amount")
    if category == "납부" and not isinstance(amount, int):
        m = util.AMOUNT_RE.search(label)
        amount = util.parse_amount(m.group(1), m.group(2)) if m else None
    return {
        "label": label,
        "category": category,
        "required": bool(row.get("required")),
        "amount": amount if category == "납부" else None,
        "pay_method": row.get("pay_method"),
        "source": row.get("source") or {"line": None, "quote": ""},
    }


def _normalize_analysis(raw: dict, base_date: str) -> dict | None:
    """앞 도구의 응답(전체든 가벼운 요약이든)을 extract.analyze와 같은 모양으로 맞춘다."""
    doc = raw.get("document")
    if not isinstance(doc, dict):
        # 일정·항목만 있는 결과(extract_deadlines·build_checklist)도 이어 쓸 수 있게
        # 최소한의 문서 정보를 채워 받아 준다(제목만 비어 있음).
        if not isinstance(raw.get("documents") or raw.get("items") or raw.get("events"), list):
            return None
        doc = {"title": raw.get("document_title") or "제목 미확인 안내문"}
    doc = dict(doc)
    type_label = doc.get("doc_type_label") or doc.get("type") or "일반 안내문"
    doc.setdefault("doc_type", extract.DOC_TYPE_CODE.get(type_label, "general"))
    doc["doc_type_label"] = type_label
    doc.setdefault("title", "제목 미확인 안내문")
    doc.setdefault("issuer", "")
    audience = doc.get("audience") or []
    doc["audience"] = [audience] if isinstance(audience, str) else list(audience)
    doc.setdefault("venue", "")
    doc.setdefault("gathering", "")
    doc.setdefault("venues", {"event": doc.get("venue") or "", "gathering": doc.get("gathering") or "",
                               "text": doc.get("venue") or doc.get("gathering") or ""})
    doc.setdefault("summary", "")
    doc.setdefault("sections", [])
    doc.setdefault("char_count", 0)
    doc.setdefault("line_count", 0)
    doc.setdefault("links", [])
    doc.setdefault("accounts", [])

    event_rows = raw.get("deadlines")
    if not isinstance(event_rows, list):
        event_rows = raw.get("events") if isinstance(raw.get("events"), list) else []
    events = [e for e in (_coerce_event(r) for r in event_rows) if e]
    events.sort(key=lambda e: (e["start"], e["start_time"] or "99:99",
                               extract.KIND_ORDER.get(e["kind"], 99), e["label"]))
    for n, ev in enumerate(events, start=1):
        ev["id"] = f"E{n:02d}"

    item_rows = raw.get("items")
    if not isinstance(item_rows, list):
        item_rows = []
    items = [i for i in (_coerce_item(r) for r in item_rows) if i]

    warnings = [str(w) for w in (raw.get("warnings") or []) if str(w).strip()]
    cautions = [str(c) for c in (raw.get("cautions") or []) if str(c).strip()]

    return {
        "base_date": base_date,
        "document": doc,
        "deadlines": events,
        "items": items,
        "eligibility": list(raw.get("eligibility") or []),
        "cautions": cautions,
        "contacts": raw.get("contacts") or {"phones": [], "emails": [], "inquiry_lines": []},
        "costs": list(raw.get("costs") or []),
        "benefits": list(raw.get("benefits") or []),
        "warnings": warnings,
        "stats": raw.get("stats") or {
            "deadlines": len(events),
            "hard_deadlines": sum(1 for e in events if e["is_deadline"]),
            "items": len(items),
            "documents": sum(1 for i in items if i["category"] == "서류"),
            "supplies": sum(1 for i in items if i["category"] in ("준비물", "복장")),
            "payments": sum(1 for i in items if i["category"] == "납부"),
            "eligibility": len(raw.get("eligibility") or []),
            "cautions": len(cautions),
        },
    }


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


def _full_export(a: dict, base_date: str, src: str, calendar_name: str, mode: str = "full",
                 ics_note: str | None = None) -> dict:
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
    result = ics_mod.build(a, fp, base_date, calendar_name, mode=mode, ics_note=ics_note)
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

def _doc_head(doc: dict, with_audience: bool = False) -> dict:
    """도구 응답의 문서 머리말. 비어 있는 장소·집결지 키는 넣지 않아 응답을 짧게 유지한다."""
    head = {"title": doc["title"], "type": doc["doc_type_label"], "issuer": doc["issuer"]}
    if with_audience:
        head["audience"] = doc["audience"]
    if doc.get("venue"):
        head["venue"] = doc["venue"]
    if doc.get("gathering"):
        head["gathering"] = doc["gathering"]
    head["summary"] = doc["summary"]
    return head


def parse_notice(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "parse_notice")
    doc = a["document"]
    deadlines = _full_deadlines(a, base_date, src)
    events = [
        _event_row(ev)
        for ev in deadlines["events"]
    ]
    body = {
        "document": _doc_head(doc, with_audience=True),
        "stats": a["stats"],
        "events": events,
        "next": (
            {"label": deadlines["next"]["label"], "d_day": deadlines["next"]["d_day"]}
            if deadlines.get("next") else None
        ),
        "warnings": a["warnings"],
    }
    if doc.get("links"):
        body["document"]["links"] = [l["url"] for l in doc["links"][:3]]
    if doc.get("accounts"):
        body["document"]["accounts"] = [a_["masked"] for a_ in doc["accounts"][:2]]
    return _compact(_finish("parse_notice", body, base_date, src, a))


def _event_row(ev: dict) -> dict:
    """일정 한 건의 경량 표현(각 도구가 같은 모양을 쓴다)."""
    row = {"id": ev["id"], "label": ev["label"], "kind": ev["kind_label"], "when": util.when_text(ev)}
    if ev.get("d_day"):
        row["d_day"] = ev["d_day"]
    if ev["is_deadline"]:
        row["deadline"] = True
    if ev.get("reserve"):
        row["reserve"] = True
    if ev.get("rrule"):
        # 반복 일정: 첫 발생일이 when에 오고, 반복 규칙은 rrule(기계용)·repeat(사람용).
        row["rrule"] = ev["rrule"]
        rec = ev.get("recurrence") or {}
        row["repeat"] = rec.get("text") or "반복"
        row.update(_recurrence_fields(rec))
    return row


def _recurrence_fields(rec: dict) -> dict:
    """반복 일정의 종료일·마지막 실제 회차(각 도구 공통).

    기간 표기 끝(until)과 마지막 회차(last)가 다르면, 종료일을 보고 요일을 착각하지 않게
    until_note에 둘을 함께 적는다(v1.9).
    """
    out: dict = {}
    until = rec.get("until")
    if until:
        out["until"] = until
    last = rec.get("last")
    if not last:
        return out
    try:
        wd = rec.get("last_weekday") or D.weekday_of(dt.date.fromisoformat(last))
        out["last"] = f"{last}({wd})"
        if until and last != until:
            uwd = D.weekday_of(dt.date.fromisoformat(until))
            out["until_note"] = f"마지막 회차 {last}({wd}) · 기간 끝 {until}({uwd})"
    except ValueError:
        pass
    return out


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
        if ev["reserve"]:
            row["reserve"] = True
        if ev.get("rrule"):
            row["rrule"] = ev["rrule"]
            rec = ev.get("recurrence") or {}
            row["repeat"] = rec.get("text") or "반복"
            row.update(_recurrence_fields(rec))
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
        if it.get("account"):
            row["account"] = it["account"]
        rows.append(row)
    body = {
        "total": full["checklist"]["total"],
        "counts": full["checklist"]["counts"],
        "items": rows,
        "urgent_count": full["checklist"].get("urgent_count", 0),
        "urgent": [
            {"item": u["item"][:CHECK_LABEL_MAX], "cat": u["cat"], "due": u["due"], "d_day": u["d_day"]}
            for u in full["checklist"].get("urgent", [])
        ],
        "warnings": full["warnings"],
    }
    links = [r.get("link") for r in full["checklist"]["items"] if r.get("link")]
    if links:
        body["apply_links"] = links[:3]
    return _compact(_finish("build_checklist", body, base_date, src, a))


def export_ics_calendar(args: dict) -> dict:
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "export_ics_calendar")
    ics_mode = str(args.get("ics") or "none").lower()
    if ics_mode not in ("none", "compact", "full"):
        return _error("invalid_input", "ics는 none·compact·full 중 하나입니다", "export_ics_calendar")
    calendar_name = str(args.get("calendar_name") or "챙김 일정")
    # 필요한 모드만 한 번 만든다(링크·카톡·파일명은 두 모드가 같으므로 ICS 원문만 모드에 따라 다르다).
    mode = "full" if ics_mode == "full" else "compact"
    ics_note = None
    if ics_mode == "none":
        ics_note = '※ 캘린더 파일(.ics)은 ics:"compact"로 다시 요청하면 받을 수 있어요 — 챙김'
    full = _full_export(a, base_date, src, calendar_name, mode=mode, ics_note=ics_note)
    if not full.get("ok"):
        return full
    links = [g["url"] for g in full["google_links"]] if args.get("links", True) else []
    body = {
        "event_count": full["event_count"],
        "filename": full["filename_hint"],
        "google_links": links,
        "kakao_text": full["kakao_text"] if args.get("kakao", True) else "",
        "calendar_fingerprint": full["calendar_fingerprint"],
    }
    if ics_mode in ("compact", "full"):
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
        "venue": result["venue"],
        "gathering": result["gathering"],
        "cautions": result["cautions"],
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


# ---------------------------------------------------------------------------
# 여러 안내문 통합(merge_notices)
# ---------------------------------------------------------------------------

MERGE_EVENTS_MAX = 6
MERGE_URGENT_MAX = 6
MERGE_LINKS_MAX = 1
# 문서별 준비물 한 줄 폭 — 글자 중간에서 끊지 않고 항목 단위로 자른다.
MERGE_SUPPLY_MAX = 45


def merge_notices(args: dict) -> dict:
    """안내문 2~5건의 일정·마감·긴급 할 일·준비물을 합쳐 시간순으로 반환한다."""
    try:
        base_date, base_source = _base(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "merge_notices")
    notices = args.get("notices")
    if not isinstance(notices, list) or not (2 <= len(notices) <= 5):
        return _error("invalid_input", "notices는 안내문 원문 2~5건의 목록이어야 합니다", "merge_notices")
    texts: list[str] = []
    for i, value in enumerate(notices, start=1):
        if not isinstance(value, str) or len(value.strip()) < 20:
            return _error("invalid_input", f"notices[{i}] 안내문 원문이 필요합니다(최소 20자)", "merge_notices")
        texts.append(value)

    base = dt.date.fromisoformat(base_date)
    analyses = [extract.analyze(t, base_date, "") for t in texts]

    documents: list[dict] = []
    events: list[dict] = []
    urgent: list[dict] = []
    supplies: list[dict] = []
    supply_count = 0
    calendar_links: list[dict] = []

    for idx, a in enumerate(analyses, start=1):
        title = a["document"]["title"]
        documents.append({
            "doc": idx,
            "title": title[:16],
            "events": len(a["deadlines"]),
            "items": len(a["items"]),
        })
        for ev in a["deadlines"]:
            anchor = ev["end"] if ev["is_deadline"] else ev["start"]
            row = {
                "doc": idx,
                "label": ev["label"],
                "kind": ev["kind_label"],
                "kind_code": ev["kind"],
                "when": util.when_text(ev),
                "d_day": D.d_day(base, anchor)["label"],
                "start": ev["start"],
                "start_time": ev["start_time"],
                "deadline": ev["is_deadline"],
                "event_id": ev["id"],
            }
            if ev.get("rrule"):
                row["rrule"] = ev["rrule"]
                fields = _recurrence_fields(ev.get("recurrence") or {})
                if fields.get("until"):
                    row["until"] = fields["until"]
                if fields.get("last"):
                    row["last"] = fields["last"]
            events.append(row)
        check = cl.build(a, base_date)
        groups: dict[tuple, list[dict]] = {}
        for it in check["items"]:
            if it.get("due_days") is not None and 0 <= it["due_days"] <= 3:
                groups.setdefault((it["category"], it.get("due"), it.get("due_time")), []).append(it)
        for members in groups.values():
            first = members[0]
            urgent.append({
                "doc": idx,
                "item": (
                    first["label"][:CHECK_LABEL_MAX]
                    if len(members) == 1
                    else _group_line(first["category"], [m["label"] for m in members])
                ),
                "cat": first["category"],
                "due": _due_text(first),
                "d_day": first["d_day"],
                "due_days": first["due_days"],
            })
        supply_labels = [it["label"] for it in a["items"] if it["category"] in SUPPLY_CATS]
        supply_count += len(supply_labels)
        if supply_labels:
            supplies.append({"doc": idx, "items": _list_line(supply_labels, MERGE_SUPPLY_MAX), "count": len(supply_labels)})
        if a["deadlines"]:
            fp = util.fingerprint({"document": a["document"], "deadlines": a["deadlines"],
                                   "base_date": base_date})
            built = ics_mod.build(a, fp, base_date, "챙김 일정", mode="compact")
            deadline_ids = {ev["id"] for ev in a["deadlines"] if ev["is_deadline"]}
            picked = [g for g in built["google_links"] if g["event_id"] in deadline_ids] or built["google_links"][:1]
            for g in picked[:1]:
                calendar_links.append({"doc": idx, "label": g["label"][:24], "url": g["url"]})

    warnings = _merge_warnings(analyses)

    events.sort(key=lambda e: (e["start"], e["start_time"] or "99:99",
                               extract.KIND_ORDER.get(e["kind_code"], 99), e["doc"], e["label"]))
    for n, row in enumerate(events, start=1):
        row["id"] = f"M{n:02d}"
    urgent.sort(key=lambda u: (u["due_days"], u["item"]))

    deadlines = [e for e in events if e["deadline"]]
    first = deadlines[0] if deadlines else (events[0] if events else None)
    shown_events = events[:MERGE_EVENTS_MAX]
    if len(shown_events) < len(events):
        warnings.append(f"가까운 일정 {len(shown_events)}건만 표시(전체 {len(events)}건)")
    body = {
        "notice_count": len(analyses),
        "documents": documents,
        "counts": {
            "events": len(events),
            "deadlines": len(deadlines),
            "items": sum(len(a["items"]) for a in analyses),
            "supplies": supply_count,
            "urgent": len(urgent),
        },
        "next": (
            {"doc": first["doc"], "label": first["label"],
             "d_day": first["d_day"], "when": first["when"]}
            if first else None
        ),
        "urgent": [
            {"doc": u["doc"], "item": u["item"], "cat": u["cat"], "due": u["due"], "d_day": u["d_day"]}
            for u in urgent[:MERGE_URGENT_MAX]
        ],
        "events": [
            {"doc": e["doc"], "label": e["label"], "when": e["when"],
             "d_day": e["d_day"], **({"deadline": True} if e["deadline"] else {}),
             **({"rrule": e["rrule"]} if e.get("rrule") else {}),
             **({"until": e["until"]} if e.get("until") else {}),
             **({"last": e["last"]} if e.get("last") else {})}
            for e in shown_events
        ],
        "supplies": supplies,
        "calendar_links": calendar_links[:MERGE_LINKS_MAX],
        "warnings": warnings,
    }
    result = _finish("merge_notices", body, base_date, base_source)
    return _fit_merge(result)


def _merge_warnings(analyses: list[dict]) -> list[str]:
    """문서 여러 건의 경고를 한 벌로 모은다(같은 안내는 숫자만 합산)."""
    year = reserve = 0
    specific: list[str] = []
    for idx, a in enumerate(analyses, start=1):
        for w in a["warnings"]:
            m = re.search(r"연도 표기가 없는 일정 (\d+)건", w)
            if m:
                year += int(m.group(1))
                continue
            m = re.search(r"순연되는 날짜 (\d+)건", w)
            if m:
                reserve += int(m.group(1))
                continue
            if w.startswith("시간 표기가 없는") or w.startswith("제출서류") or w.startswith("준비물 항목이 없"):
                continue
            line = f"{idx}번 문서: {w}"
            if line not in specific:
                specific.append(line[:80])
    out: list[str] = []
    if year:
        out.append(f"연도 표기가 없는 일정 {year}건은 기준일 기준으로 추정했습니다")
    if reserve:
        out.append(f"우천 등 순연 예비일 {reserve}건은 일정이 아니라 예비일로 구분했습니다")
    out += specific[:2]
    return out


def _fit_merge(result: dict, limit: int = MAX_TOOL_CHARS) -> dict:
    """통합 응답이 2,000자를 넘지 않게 목록을 뒤에서부터 줄이고, 줄인 사실을 남긴다."""
    note = "2,000자 제한으로 일부만 표시 — 전체는 도구별 응답에서 확인할 수 있습니다"
    reserve = len(note) + 20

    def over() -> bool:
        return _json_size(result) + reserve > limit

    if _json_size(result) <= limit:
        return result

    trimmed: list[str] = []
    for key, floor in (("calendar_links", 0), ("events", 5), ("urgent", 3),
                       ("events", 3), ("supplies", 2), ("urgent", 1), ("events", 1)):
        arr = list(result.get(key) or [])
        while over() and len(arr) > floor:
            arr = arr[:-1]
            result[key] = arr
            if key not in trimmed:
                trimmed.append(key)
    if over() and result.get("documents"):
        result["documents"] = [
            {"doc": d["doc"], "title": d["title"][:12], "events": d["events"], "items": d["items"]}
            for d in result.get("documents") or []
        ]
        trimmed.append("documents")
    if trimmed:
        result["trimmed"] = True
        result.setdefault("warnings", []).append(note)
    return result


def _compact(result: dict) -> dict:
    """응답이 도구 1회 상한(MAX_TOOL_CHARS)을 넘지 않도록 확인한다.

    넘으면 경고를 남기되 결과 자체는 줄이지 않는다(일정·체크리스트를 잘라내면 오히려 오해를 만든다).
    """
    size = _json_size(result)
    if size > MAX_TOOL_CHARS:
        result.setdefault("warnings", []).append(
            f"응답이 {size:,}자로 깁니다 — 문서가 길면 일부 항목이 생략될 수 있습니다"
        )
    return result


def _json_size(obj) -> int:
    """에이전트가 읽는 JSON 글자 수(사람이 세는 그대로, 공백 포함)."""
    return len(json.dumps(obj, ensure_ascii=False))


def analyze_notice(args: dict) -> dict:
    """원샷 통합: 요약·일정·마감·체크리스트·긴급 할 일·캘린더 링크·카톡·지문을 2,000자 이내로."""
    try:
        a, base_date, src = _run_analysis(args)
    except ValueError as e:
        return _error("invalid_input", str(e), "analyze_notice")
    deadlines = _full_deadlines(a, base_date, src)
    checklist = _full_checklist(a, base_date, src).get("checklist") or {}
    doc = a["document"]

    events_all = deadlines["events"]
    events = [_event_row(ev) for ev in events_all[:ANALYZE_EVENTS_MAX]]
    counts = {
        "events": deadlines["counts"]["total"],
        "deadlines": deadlines["counts"]["hard"],
        "items": checklist.get("total", 0),
        "documents": a["stats"].get("documents", 0),
        "supplies": a["stats"].get("supplies", 0),
        "payments": a["stats"].get("payments", 0),
    }
    urgent = _urgent_rows(checklist.get("items", []))
    # 긴급 항목은 urgent에 이미 들어가므로 todo에서는 빼서 같은 내용을 두 번 보내지 않는다.
    urgent_keys = {it["label"] for it in checklist.get("items", [])
                   if it.get("due_days") is not None and 0 <= it["due_days"] <= 3}
    todo = _todo_rows(checklist.get("items", []), urgent_keys)

    want_links = args.get("links", True) is not False
    want_kakao = bool(args.get("kakao", False))
    export: dict = {}
    filename = None
    if want_links or want_kakao:
        export = _full_export(
            a, base_date, src, "챙김 일정", mode="compact",
            ics_note="※ 이번 응답에는 캘린더 파일을 넣지 않았습니다 — 챙김",
        )
        if export.get("ok"):
            filename = export["filename_hint"]
    elif a["deadlines"]:
        # 링크도 카톡도 필요 없으면 ICS는 만들지 않고 파일 이름만 계산한다.
        filename = ics_mod._filename(a)
    calendar_links: list[dict] = []
    if want_links and export.get("ok"):
        deadline_ids = {ev["id"] for ev in a["deadlines"] if ev["is_deadline"]}
        picked = [g for g in export["google_links"] if g["event_id"] in deadline_ids] or export["google_links"][:2]
        calendar_links = [{"label": g["label"], "url": g["url"], "event_id": g["event_id"]} for g in picked[:1]]

    warnings = _compact_warnings(a["warnings"])
    if len(events_all) > len(events):
        # 잘렸다는 사실을 숫자로 밝힌다(나머지는 extract_deadlines·문서별 도구에서 확인).
        warnings.append(f"일정 {len(events)}건만 표시(전체 {len(events_all)}건)")
    body = {
        "document": _doc_head(doc),
        "counts": counts,
        "next": (
            {"label": deadlines["next"]["label"], "d_day": deadlines["next"]["d_day"],
             "when": util.when_text(deadlines["next"])}
            if deadlines.get("next") else None
        ),
        "events": events,
        "urgent": urgent,
        "todo": todo,
        "calendar_links": calendar_links,
        "filename": filename,
        "warnings": warnings,
    }
    if want_kakao and export.get("ok"):
        body["kakao_text"] = export["kakao_text"]

    result = _finish("analyze_notice", body, base_date, src, a)
    return _compact(_fit(result))


SUPPLY_CATS = ("준비물", "복장")
# 일정 항목은 events 목록에 그대로 담기므로 원샷 응답의 todo에서는 다시 쓰지 않는다.
TODO_SKIP_CATS = ("일정",)
GROUP_LINE_MAX = 90
# 원샷 응답에 담는 일정 개수 — 넘치면 '일정 4건만 표시(전체 N건)' 경고를 함께 보낸다.
ANALYZE_EVENTS_MAX = 4

# 원샷 응답에서 한 줄로 묶어도 되는 일반 안내 경고(문서 해석 결과를 다시 말할 뿐인 것).
_GENERIC_WARNINGS = (
    (r"연도 표기가 없는 일정 (\d+)건", "연도 추정 {}건"),
    (r"우천 등으로 순연되는 날짜 (\d+)건", "예비일 {}건"),
    (r"시간 표기가 없는 일정 (\d+)건", "종일 {}건"),
)


def _compact_warnings(warnings: list[str]) -> list[str]:
    """원샷 응답의 경고를 짧게 만든다.

    문서 해석에 늘 붙는 일반 안내(연도 추정·예비일·종일)는 한 줄(참고: …)로 모으고,
    사용자가 반드시 봐야 하는 경고(요일 불일치·과거 상대 날짜·누락)는 그대로 남긴다.
    """
    if not warnings:
        return []
    kept: list[str] = []
    marks: list[str] = []
    for w in warnings:
        matched = False
        for pattern, template in _GENERIC_WARNINGS:
            m = re.search(pattern, w)
            if m:
                marks.append(template.format(m.group(1)))
                matched = True
                break
        if matched:
            continue
        if w.startswith("제출서류 항목을 찾지 못했") or w.startswith("준비물 항목이 없"):
            continue
        kept.append(w)
    if marks:
        kept.append("참고: " + " · ".join(marks))
    return kept


def _todo_rows(items: list[dict], urgent_keys: set[str]) -> list[dict]:
    """체크리스트를 원샷 응답용 한 줄씩으로 만든다.

    - 일정 항목은 events 목록에 이미 있어 todo에서는 뺀다(같은 내용을 두 번 보내지 않는다).
    - 같은 종류가 같은 기한이면 '서류 3개: A, B, C'·'준비물 5개: …'처럼 한 줄로 묶어
      2,000자 제한 안에 체크리스트 전체가 들어가게 한다.
    """
    groups: dict[tuple, list[dict]] = {}
    for it in items:
        if it["label"] in urgent_keys or it["category"] in TODO_SKIP_CATS:
            continue
        key = (it["category"], it.get("due"), it.get("due_time"))
        groups.setdefault(key, []).append(it)

    rows: list[dict] = []
    for members in groups.values():
        first = members[0]
        cat = first["category"]
        row: dict = {"cat": cat}
        if len(members) == 1:
            row["item"] = first["label"][:CHECK_LABEL_MAX]
            if first.get("required"):
                row["required"] = True
        else:
            row["item"] = _group_line(cat, [m["label"] for m in members])
            if any(m.get("required") for m in members):
                row["required"] = True
        due = _due_text(first)
        if due:
            row["due"] = due
        if first.get("d_day"):
            row["d_day"] = first["d_day"]
        rows.append(row)
    return rows


def _urgent_rows(items: list[dict]) -> list[dict]:
    """D-0~D-3 항목. 같은 종류·같은 기한은 한 줄로 묶어 응답을 짧게 유지한다."""
    groups: dict[tuple, list[dict]] = {}
    for it in items:
        days = it.get("due_days")
        if days is None or not (0 <= days <= 3):
            continue
        groups.setdefault((it["category"], it.get("due"), it.get("due_time")), []).append(it)
    rows: list[dict] = []
    for members in groups.values():
        first = members[0]
        row: dict = {"cat": first["category"]}
        if len(members) == 1:
            row["item"] = first["label"][:CHECK_LABEL_MAX]
        else:
            row["item"] = _group_line(first["category"], [m["label"] for m in members])
        due = _due_text(first)
        if due:
            row["due"] = due
        if first.get("d_day"):
            row["d_day"] = first["d_day"]
        rows.append(row)
    return rows


def _group_line(cat: str, labels: list[str]) -> str:
    """'서류 3개: A, B, C' — 항목 이름은 중간에서 자르지 않고 통째로 넣는다.

    폭을 넘으면 담은 것만 적고 '외 N개'로 남은 개수를 밝혀 누락이 없음을 보인다.
    """
    head = f"{cat} {len(labels)}개: "
    return head + _list_line(labels, GROUP_LINE_MAX - len(head))


def _list_line(labels: list[str], limit: int) -> str:
    """항목 단위로 자르고 '외 N개'를 붙인다(글자 중간에서 끊지 않는다)."""
    names = _bare_label(labels)
    joined = ", ".join(names)
    if len(joined) <= limit:
        return joined
    keep: list[str] = []
    for n, name in enumerate(names):
        left = len(names) - (n + 1)
        tail = f" 외 {left}개" if left else ""
        if len(", ".join(keep + [name])) + len(tail) > limit:
            break
        keep.append(name)
    left = len(names) - len(keep)
    if not keep:
        # 첫 항목부터 긴 경우에도 글자를 반쯤 자르지 않고 개수만 밝힌다.
        return f"{names[0][:max(0, limit - len(f' 외 {left}개') - 1)]}… 외 {left - 1}개" if left > 1 else names[0][:limit]
    return ", ".join(keep) + (f" 외 {left}개" if left else "")


def _bare_label(labels: list[str]) -> list[str]:
    """'확인: …'처럼 종류를 다시 붙인 항목은 종류 접두어를 걷어 낸다."""
    return [re.sub(r"^확인:\s*", "", label) for label in labels]


def _due_text(item: dict) -> str | None:
    due = item.get("due")
    if not due:
        return None
    text = due[5:].replace("-", "/") if len(due) == 10 else due
    return text + (f" {item['due_time']}" if item.get("due_time") else "")


def _fit(result: dict, limit: int = MAX_TOOL_CHARS) -> dict:
    """응답이 도구 상한을 넘지 않게, 우선순위가 낮은 긴 목록부터 줄인다.

    줄인 사실은 trimmed 플래그와 경고로 남긴다(자르고 숨기지 않는다).
    경고 문구가 들어갈 자리까지 미리 계산해, 결과는 항상 상한 이내로 돌려준다.
    """
    note = "2,000자 제한으로 일부만 표시 — 전체는 도구별 응답에서 확인할 수 있습니다"
    reserve = len(note) + 20  # 경고 문구·trimmed 플래그가 차지할 자리

    def size() -> int:
        return _json_size(result)

    # 상한 이내면 손대지 않는다(줄일 필요가 없는데 링크를 빼지 않는다).
    if size() <= limit:
        return result

    def over() -> bool:
        return size() + reserve > limit

    trimmed: list[str] = []

    def shrink_list(key: str, floor: int) -> None:
        arr = list(result.get(key) or [])
        changed = False
        while over() and len(arr) > floor:
            arr = arr[:-1]
            changed = True
        if changed:
            result[key] = arr
            trimmed.append(key)

    def shrink_kakao(floor: int) -> None:
        text = result.get("kakao_text")
        if not text:
            return
        lines = text.split("\n")
        changed = False
        while over() and len(lines) > floor:
            lines = lines[:-1]
            changed = True
        if changed:
            result["kakao_text"] = "\n".join(lines)
            trimmed.append("kakao")

    # 우선순위가 낮은 것부터: 카톡 → 캘린더 링크 → 일정 목록 → 문서 요약 → 그 밖의 필드
    shrink_kakao(5)
    shrink_list("calendar_links", 0)
    shrink_list("events", 3)
    doc0 = dict(result.get("document") or {})
    if over() and len(doc0.get("summary") or "") > 90:
        doc0["summary"] = (doc0["summary"] or "")[:90].rstrip() + "…"
        result["document"] = doc0
        trimmed.append("summary")
    shrink_kakao(2)
    shrink_list("events", 2)
    shrink_list("events", 1)

    if over():
        doc = dict(result.get("document") or {})
        summary = doc.get("summary") or ""
        if len(summary) > 110:
            doc["summary"] = summary[:110].rstrip() + "…"
            result["document"] = doc
            if "summary" not in trimmed:
                trimmed.append("summary")
    if over() and result.get("filename"):
        result.pop("filename", None)
        trimmed.append("filename")
    if over() and result.get("warnings"):
        result["warnings"] = [w for w in result["warnings"] if "제한으로 일부만" not in w][:2]
        trimmed.append("warnings")
    if over() and result.get("next"):
        result.pop("next", None)
        trimmed.append("next")
    if over():
        doc = dict(result.get("document") or {})
        doc.pop("gathering", None)
        result["document"] = doc
        trimmed.append("gathering")
    if over():
        doc = dict(result.get("document") or {})
        doc.pop("venue", None)
        result["document"] = doc
        trimmed.append("venue")
    shrink_list("urgent", 2)
    shrink_list("urgent", 1)
    shrink_list("todo", 3)
    shrink_list("todo", 1)

    if trimmed:
        result["trimmed"] = True
        result.setdefault("warnings", []).append(note)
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
        "apply_links": [r.get("link") for r in (check.get("checklist") or {}).get("items", []) if r.get("link")][:3],
        "calendar_links": [
            {"label": g["label"], "url": g["url"]} for g in (export.get("google_links") or [])[:3]
        ],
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
        "안내문·공고문 원문 텍스트. 유치원·어린이집 알림장, "
        "초등학교 가정통신문, 공고문을 지원합니다."
    ),
}
_BASE_PROP = {
    "type": "string",
    "description": "D-day 계산 기준일(YYYY-MM-DD 형식).",
    "examples": ["2026-12-01"],
}

TOOLS = [
    {
        "name": "analyze_notice",
        "title": "원샷 안내문 정리",
        "description": (
            "안내문 원문에서 요약·일정·마감·체크리스트·긴급 할 일(D-0~D-3)·구글 캘린더 링크를 "
            "추출해 2,000자 이내 JSON으로 반환합니다. "
            "links·kakao 옵션으로 캘린더 링크와 카톡 공유 문구 포함 여부를 선택할 수 있습니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {"type": "object", "description": "다른 도구의 결과 객체(선택)"},
                "links": {
                    "type": "boolean",
                    "default": True,
                    "description": "구글 캘린더 링크 포함 여부(마감 일정 최대 1개)",
                },
                "kakao": {"type": "boolean", "default": False, "description": "카톡 붙여넣기 문구 포함"},
            },
            "anyOf": [{"required": ["text"]}, {"required": ["analysis"]}],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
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
            "'하원 시간 변경'처럼 신청·제출 글자 없이 변경만 적힌 마감도 마감(deadline: true)으로 표시합니다. "
            "반복 일정에는 종료일(until)과 실제 마지막 회차(last, until_note)를 함께 담습니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {
                    "type": "object",
                    "description": "다른 도구의 결과 객체(선택).",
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
            "일정·준비물·제출서류·납부를 '무엇을 언제까지' 기준으로 정렬한 체크리스트로 만듭니다. "
            "각 항목은 item(할 일), cat(서류·납부·준비물·복장·일정·확인), due(12/08 16:00 형식), "
            "d_day를 담고, 꼭 해야 하는 항목만 required: true 입니다. "
            "서류는 제출 마감에, 준비물은 행사 전날에, 납부는 납부 기한에 자동으로 기한을 붙입니다. "
            "스쿨뱅킹·자동이체·CMS 출금은 note에 '출금일 전 계좌 잔액 확인'을 답니다. "
            "신청 링크는 apply_links 필드에 담깁니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {"type": "object", "description": "다른 도구의 결과 객체(선택)"},
            },
            "anyOf": [{"required": ["text"]}, {"required": ["analysis"]}],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "export_ics_calendar",
        "title": "캘린더 링크·카톡 요약 내보내기",
        "description": (
            "추출한 일정으로 구글 캘린더 링크(google_links), 카카오톡 요약 문구(kakao_text), "
            "캘린더 파일 이름(filename)을 반환합니다. "
            "ics 옵션('none', 'compact', 'full')에 따라 ICS 원문 포함 여부를 결정하며, "
            "여러 날 기간 일정은 시작일부터 마지막 날까지 포함합니다. "
            "반복 일정은 ICS의 RRULE 줄과 구글 캘린더 링크의 recur 값으로 함께 전달되고, "
            "기간이 적힌 반복은 종료일(UNTIL)까지 반복됩니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": _TEXT_PROP,
                "base_date": _BASE_PROP,
                "analysis": {"type": "object", "description": "다른 도구의 결과 객체(선택)"},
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
            "이전 안내문(old_text)과 새 안내문(new_text)을 비교해 "
            "일정 추가·삭제·날짜/시간 변경, 납부 금액 변경, 장소·유의사항·준비물·제출서류 증감을 "
            "구조화 JSON과 한 줄 요약(summary)으로 반환합니다."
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
    {
        "name": "merge_notices",
        "title": "여러 안내문 통합 정리",
        "description": (
            "안내문 원문 2~5건을 받아 각 문서의 일정·마감·긴급 할 일(D-0~D-3)·준비물을 "
            "기준일(base_date)로 합산하고 시간순으로 정렬해 2,000자 이내 JSON으로 반환합니다. "
            "응답에는 문서별 요약(documents), 통합 일정(events), 긴급 할 일(urgent), "
            "문서별 준비물(supplies), 구글 캘린더 링크(calendar_links)가 포함됩니다."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "notices": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": 5,
                    "description": (
                        "안내문 원문 텍스트 목록(2~5건). 유치원·어린이집 알림장, "
                        "초등학교 가정통신문, 공고문을 지원합니다."
                    ),
                },
                "base_date": _BASE_PROP,
            },
            "required": ["notices"],
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
]

HANDLERS = {
    "analyze_notice": analyze_notice,
    "parse_notice": parse_notice,
    "extract_deadlines": extract_deadlines,
    "build_checklist": build_checklist,
    "export_ics_calendar": export_ics_calendar,
    "diff_notices": diff_notices,
    "merge_notices": merge_notices,
}


def call_tool(name: str, args: dict | None) -> dict:
    handler = HANDLERS.get(name)
    if handler is None:
        return _error("unknown_tool", f"알 수 없는 도구입니다: {name}")
    try:
        return handler(args or {})
    except Exception as e:  # noqa: BLE001 - 엔드포인트는 어떤 경우에도 응답해야 한다
        return _error("internal_error", f"{type(e).__name__}: {e}", name)
