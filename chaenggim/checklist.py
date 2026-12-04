"""일정·준비물·서류·납부를 '오늘 무엇을 해야 하는지' 순서의 체크리스트로 바꾼다."""

from __future__ import annotations

import datetime as dt

from . import util
from . import dates as D
from .extract import PAY_AUTO_KW, PAY_MANUAL_KW

CAT_ORDER = {"서류": 0, "신청": 1, "납부": 2, "일정": 3, "준비물": 4, "복장": 5, "확인": 6}

NOTE_PAY_AUTO = "출금일 전 계좌 잔액 확인"
NOTE_PAY_MANUAL = "입금 후 확인증 보관"


def _due_key(ev: dict) -> tuple[str, str]:
    return (ev["end"], ev["end_time"] or ev["start_time"] or "99:99")


def _earliest(events: list[dict], kinds: tuple[str, ...]) -> dict | None:
    xs = [e for e in events if e["kind"] in kinds]
    if not xs:
        return None
    return min(xs, key=_due_key)


def _due_of(ev: dict | None) -> tuple[str | None, str | None]:
    if not ev:
        return None, None
    return ev["end"], ev["end_time"] or ev["start_time"]


def _is_auto_pay(item: dict) -> bool:
    """스쿨뱅킹·자동이체·CMS로 빠져나가는 납부인가."""
    method = item.get("pay_method")
    if method:
        return method == "auto"
    haystack = f"{item.get('label', '')} {(item.get('source') or {}).get('quote', '')}"
    if any(k in haystack for k in PAY_MANUAL_KW):
        return False
    return any(k in haystack for k in PAY_AUTO_KW)


def build(document: dict, base_date: str, max_cautions: int = 4) -> dict:
    events = document["deadlines"]
    items = document["items"]
    cautions = document["cautions"]
    base = dt.date.fromisoformat(base_date)

    sub = _earliest(events, ("submission",))
    app = _earliest(events, ("application", "change"))
    pay = _earliest(events, ("payment",))
    happening = _earliest(events, ("event", "ceremony"))
    last = max(events, key=_due_key) if events else None

    doc_due = sub or app or last
    pay_due = pay or sub or last
    prep_due = happening or last

    rows: list[dict] = []

    for it in items:
        if it["category"] == "서류":
            due = doc_due
            note = "제출 기한까지 원본/스캔본 준비"
        elif it["category"] == "납부":
            due = pay_due
            note = NOTE_PAY_AUTO if _is_auto_pay(it) else NOTE_PAY_MANUAL
        elif it["category"] in ("준비물", "복장"):
            due = prep_due
            note = "행사 전날 미리 챙기기"
        else:
            due = last
            note = ""
        rows.append(
            {
                "label": it["label"],
                "category": it["category"],
                "required": it["required"],
                "due": _due_of(due)[0],
                "due_time": _due_of(due)[1],
                "due_source": due["label"] if due else None,
                "note": note,
                "source": it["source"],
            }
        )

    for ev in events:
        if ev["kind"] in ("application", "change"):
            # '방과후 수강 신청'·'하원 시간 변경'처럼 사용자가 직접 해야 하는 신청·변경 마감도 할 일로 세운다.
            rows.append(
                {
                    "label": f"{ev['label']} 마감 확인",
                    "category": "신청",
                    "required": True,
                    "due": ev["end"],
                    "due_time": ev["end_time"] or ev["start_time"],
                    "due_source": ev["label"],
                    "note": ev["kind_label"],
                    "source": ev["source"],
                }
            )

    for ev in events:
        if ev["kind"] in ("event", "ceremony", "result", "review"):
            rows.append(
                {
                    "label": f"「{ev['label']}」 일정 확인",
                    "category": "일정",
                    "required": True,
                    "due": ev["start"],
                    "due_time": ev["start_time"],
                    "due_source": ev["label"],
                    "note": ev["kind_label"],
                    "source": ev["source"],
                }
            )

    confirm_due = None
    for c in cautions[:max_cautions]:
        rows.append(
            {
                "label": f"확인: {c}",
                "category": "확인",
                "required": False,
                "due": _due_of(confirm_due)[0],
                "due_time": None,
                "due_source": confirm_due["label"] if confirm_due else None,
                "note": "놓치면 접수·참가가 취소될 수 있는 조건",
                "source": {"line": None, "quote": c},
            }
        )

    rows.sort(
        key=lambda r: (
            r["due"] or "9999-12-31",
            r["due_time"] or "99:99",
            CAT_ORDER.get(r["category"], 99),
            r["label"],
        )
    )

    out = []
    for n, r in enumerate(rows, start=1):
        dd = D.d_day(base, r["due"]) if r["due"] else None
        out.append(
            {
                "id": f"C{n:02d}",
                "label": r["label"],
                "category": r["category"],
                "required": r["required"],
                "due": r["due"],
                "due_time": r["due_time"],
                "d_day": dd["label"] if dd else None,
                "due_days": dd["days"] if dd else None,
                "due_source": r["due_source"],
                "note": r["note"],
                "source": r["source"],
            }
        )

    counts = {}
    for r in out:
        counts[r["category"]] = counts.get(r["category"], 0) + 1

    return {
        "base_date": base.isoformat(),
        "items": out,
        "counts": counts,
        "total": len(out),
        "earliest": out[0]["due"] if out else None,
    }
