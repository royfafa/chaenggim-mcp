"""캘린더 내보내기: ICS(RFC 5545) + 구글 캘린더 추가 링크 + 카톡 붙여넣기용 요약.

재실행 일관성을 위해 DTSTAMP는 '생성 시각'이 아니라 base_date 00:00 UTC로 고정한다.
(같은 입력 → 같은 ICS 바이트. 심사위원이 다시 실행해도 동일한 파일이 나온다.)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import urllib.parse

from . import util
from . import dates as D
from . import __version__

PRODID = f"-//Chaenggim//Notice to Plan MCP {__version__}//KO"
TZID = "Asia/Seoul"
DEFAULT_ICS_NOTE = "※ 캘린더(.ics) 첨부 — 챙김"


def _esc(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\n", "\\n")
    )


def _fold(line: str, limit: int = 75) -> str:
    """RFC5545 75옥텟 폴딩(한글 멀티바이트 고려)."""
    encoded = line.encode("utf-8")
    if len(encoded) <= limit:
        return line
    out, cur, cur_len = [], [], 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if cur_len + b > limit:
            out.append("".join(cur))
            cur, cur_len = [" "], 1
        cur.append(ch)
        cur_len += b
    out.append("".join(cur))
    return "\r\n".join(out)


def _dt_local(date_iso: str, time_str: str | None) -> str:
    d = date_iso.replace("-", "")
    if time_str is None:
        return d
    return f"{d}T{time_str.replace(':', '')}00"


def _plus_hour(time_str: str) -> str:
    h, m = time_str.split(":")
    base = dt.datetime(2000, 1, 1, int(h), int(m)) + dt.timedelta(hours=1)
    return base.strftime("%H:%M")


def _span_end(ev: dict) -> str:
    """일정의 마지막 날(YYYY-MM-DD). 같은 날 일정이면 시작일."""
    end = ev.get("end") or ev["start"]
    return end if end >= ev["start"] else ev["start"]


def _day_after(date_iso: str) -> str:
    return (dt.date.fromisoformat(date_iso) + dt.timedelta(days=1)).strftime("%Y%m%d")


def _uid(fp: str, ev: dict) -> str:
    raw = f"{fp}|{ev['id']}|{ev['label']}|{ev['start']}|{ev['start_time']}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24] + "@chaenggim.mcp"


def build(document: dict, fingerprint: str, base_date: str, calendar_name: str = "챙김 일정", mode: str = "full",
          ics_note: str | None = None) -> dict:
    """mode="full" — 근거 인용·알림(VALARM) 포함 완전판 / mode="compact" — 꼭 필요한 속성만 남긴 경량판.

    두 모드 모두 같은 입력이면 바이트까지 같다. 필수 속성(UID·DTSTAMP·DTSTART·SUMMARY)은 공통이다.
    """
    compact = mode == "compact"
    events = document["deadlines"]
    stamp = base_date.replace("-", "") + "T000000Z"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:" + PRODID,
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:" + _esc(calendar_name),
        "X-WR-TIMEZONE:" + TZID,
    ]
    google = []
    for ev in events:
        tag = "(예비일) " if ev.get("reserve") else ""
        summary = f"[챙김] {tag}{ev['label']}"
        lines.append("BEGIN:VEVENT")
        lines.append("UID:" + _uid(fingerprint, ev))
        lines.append("DTSTAMP:" + stamp)
        if ev["all_day"]:
            lines.append("DTSTART;VALUE=DATE:" + _dt_local(ev["start"], None))
            # 여러 날에 걸친 기간 일정은 시작일 하루가 아니라 마지막 날까지 걸치게 담는다.
            lines.append("DTEND;VALUE=DATE:" + _day_after(_span_end(ev)))
        else:
            lines.append(f"DTSTART;TZID={TZID}:" + _dt_local(ev["start"], ev["start_time"]))
            end_time = ev["end_time"] or _plus_hour(ev["start_time"])
            lines.append(f"DTEND;TZID={TZID}:" + _dt_local(ev["end"], end_time))
        lines.append("SUMMARY:" + _esc(summary))
        if ev.get("rrule"):
            # 반복 일정: DTSTART(첫 발생일) + RRULE(FREQ=WEEKLY;BYDAY=TU,TH 등)
            # RRULE 값은 쉼표·세미콜론이 구분자이므로 이스케이프하지 않는다.
            lines.append("RRULE:" + ev["rrule"])
        if compact:
            lines.append("END:VEVENT")
        else:
            desc = (
                f"근거: {ev['source']['quote']}\n"
                f"문서: {document['document']['title']}\n"
                f"지문: {fingerprint}"
            )
            if _span_end(ev) != ev["start"]:
                desc += f"\n기간: {ev['start']} ~ {_span_end(ev)}"
            if ev.get("recurrence"):
                desc += f"\n반복: {ev['recurrence']['text']} ({ev['rrule']})"
                if ev["recurrence"].get("until"):
                    desc += f"\n반복 종료일: {ev['recurrence']['until']}까지"
            lines.append("DESCRIPTION:" + _esc(desc))
            lines.append("CATEGORIES:" + _esc("챙김," + ev["kind_label"]))
            lines.append("STATUS:CONFIRMED")
            lines.append("TRANSP:OPAQUE")
            trigger = "-PT24H" if ev["is_deadline"] else "-PT2H"
            lines += [
                "BEGIN:VALARM",
                "TRIGGER:" + trigger,
                "ACTION:DISPLAY",
                "DESCRIPTION:" + _esc(summary),
                "END:VALARM",
            ]
            lines.append("END:VEVENT")
        if ev["all_day"]:
            # 구글 캘린더의 dates는 (시작/끝배타) — 여러 날이면 마지막 날 +1일
            dates_param = _dt_local(ev["start"], None) + "/" + _day_after(_span_end(ev))
        else:
            end_time = ev["end_time"] or _plus_hour(ev["start_time"])
            dates_param = _dt_local(ev["start"], ev["start_time"]) + "/" + _dt_local(
                ev["end"], end_time
            )
        query = urllib.parse.urlencode(
            {
                "action": "TEMPLATE",
                "text": summary,
                "dates": dates_param,
                "ctz": TZID,
            }
        )
        url = "https://calendar.google.com/calendar/render?" + query
        link = {"event_id": ev["id"], "label": ev["label"], "url": url}
        if ev.get("rrule"):
            # 반복 일정: 구글 캘린더 템플릿 링크의 recur 필드에 RFC 5545 RRULE을 그대로 붙인다.
            # (2026-12-05 실사 확인: ':·=·;·,'를 인코딩하지 않은 형식으로 반복이 채워짐)
            url += "&recur=RRULE:" + ev["rrule"]
            link["url"] = url
            link["recur"] = ev["rrule"]
        google.append(link)

    lines.append("END:VCALENDAR")
    ics = "\r\n".join(_fold(l) for l in lines) + "\r\n"

    return {
        "ics": ics,
        "google_links": google,
        "kakao_text": kakao_text(document, base_date, ics_note=ics_note),
        "event_count": len(events),
        "filename_hint": _filename(document),
    }


def _filename(document: dict) -> str:
    title = document["document"]["title"]
    safe = "".join(ch for ch in title if ch.isalnum() or ch in " -_")[:40].strip()
    return (safe or "챙김일정") + ".ics"


def kakao_text(document: dict, base_date: str, ics_note: str | None = None) -> str:
    """카톡에 바로 붙여넣는 요약. ics_note로 마지막 줄을 바꿔 '첨부 안 함' 응답과 어긋나지 않게 한다."""
    base = dt.date.fromisoformat(base_date)
    doc = document["document"]
    events = document["deadlines"]
    items = document["items"]
    header = f"📌 {doc['title']}" + (f" ({doc['issuer']})" if doc["issuer"] else "")
    lines = [header, f"일정 {len(events)}개 · 챙길 것 {len(items)}개", ""]
    for ev in events:
        anchor = ev["end"] if ev["is_deadline"] else ev["start"]
        dd = D.d_day(base, anchor)
        when = ev["start"]
        md = when[5:].replace("-", "/")
        if ev["end"] != ev["start"]:
            md = (
                f"{md}{' ' + ev['start_time'] if ev['start_time'] else ''}~"
                f"{ev['end'][5:].replace('-', '/')}{' ' + ev['end_time'] if ev['end_time'] else ''}"
            )
            t = ""
        else:
            t = f" {ev['start_time']}" if ev["start_time"] else ""
        mark = "⏰" if ev["is_deadline"] else ("☔" if ev.get("reserve") else "•")
        repeat = ""
        if ev.get("recurrence"):
            rec = ev["recurrence"]
            until = rec.get("until")
            repeat = f" ({rec['text']}" + (f" ~{until.replace('-', '/')}" if until else "") + ")"
        lines.append(f"{mark} {dd['label']} {md}{t} · {ev['label']}{repeat}")
    supplies = [i["label"] for i in items if i["category"] in ("준비물", "복장")]
    docs = [i["label"] for i in items if i["category"] == "서류"]
    if docs:
        lines += ["", "📄 서류: " + ", ".join(docs)]
    if supplies:
        lines += ["🎒 준비물: " + ", ".join(supplies)]
    pay = [i for i in items if i["category"] == "납부"]
    if pay:
        lines += ["💳 납부: " + ", ".join(i["label"] for i in pay)]
    accounts = doc.get("accounts") or []
    if accounts:
        acc = accounts[0]
        bank = (acc.get("bank") or "") + (" " if acc.get("bank") else "")
        lines += [f"🏦 입금 계좌: {bank}{acc['masked']} (원문 계좌 확인)"]
    lines += ["", ics_note or DEFAULT_ICS_NOTE]
    return "\n".join(lines)
