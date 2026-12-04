"""도구 결과를 사람이 읽는 문장으로 바꾼다(에이전트 답변 템플릿)."""

from __future__ import annotations

from . import dates as D


def fmt_date(d: str | None, t: str | None = None) -> str:
    if not d:
        return "기한 없음"
    md = d[5:].replace("-", "/")
    return f"{md}{' ' + t if t else ''}"


def reply_markdown(result: dict) -> str:
    """run_all 결과 → 채팅 답변(마크다운)."""
    doc = result.get("document") or {}
    events = result.get("events") or []
    check = result.get("checklist") or {}
    warnings = result.get("warnings") or []

    lines = []
    lines.append(f"**{doc.get('title', '안내문')}**" + (f" · {doc['issuer']}" if doc.get("issuer") else ""))
    lines.append(doc.get("summary", ""))
    lines.append("")

    lines.append("### 📅 일정")
    for ev in events:
        span = fmt_date(ev["start"], ev["start_time"])
        if ev["end"] != ev["start"]:
            span += " ~ " + fmt_date(ev["end"], ev["end_time"])
        mark = "⏰" if ev["is_deadline"] else ("☔" if ev.get("reserve") else "•")
        repeat = f" · {ev['recurrence']['text']}" if ev.get("recurrence") else ""
        lines.append(f"- {mark} **{ev['d_day']}** {span} — {ev['label']} ({ev['kind_label']}){repeat}")
    lines.append("")

    if check.get("items"):
        lines.append(f"### ✅ 챙길 것 ({check.get('total', 0)}개)")
        for it in check["items"]:
            due = fmt_date(it["due"], it["due_time"])
            dd = f" ({it['d_day']})" if it["d_day"] else ""
            req = "필수" if it["required"] else "선택"
            lines.append(f"- [{req}] {it['label']} — {due}{dd} · {it['category']}")
        lines.append("")

    if result.get("kakao_text"):
        lines.append("### 💬 카톡에 붙여넣기")
        lines.append("```")
        lines.append(result["kakao_text"])
        lines.append("```")
        lines.append("")

    if warnings:
        lines.append("### ⚠️ 확인 필요")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    fps = result.get("tool_fingerprints") or {}
    if fps.get("export_ics_calendar"):
        lines.append(
            "_같은 문서를 다시 넣으면 같은 결과가 나옵니다_ "
            f"(지문 `{str(fps['parse_notice']).split(':')[-1][:8]}`)"
        )
    return "\n".join(lines)
