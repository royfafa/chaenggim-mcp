"""일정·준비물·서류·납부를 '오늘 무엇을 해야 하는지' 순서의 체크리스트로 바꾼다.

v1.3
- 준비물·복장 기한은 행사 당일이 아니라 **행사 전날**로 잡는다(전날 미리 챙기는 것이 목적).
- 확인(유의사항) 항목도 관련 행사일·마감에 기한을 붙인다.
- 신청 링크(구글폼·네이버폼·공식 URL)를 신청 항목에 연결하고,
  입금 계좌는 끝자리만 남긴 마스킹 값으로만 표시한다.
- D-0~D-3 항목을 urgent로 따로 묶는다.
"""

from __future__ import annotations

import datetime as dt
import re

from . import util
from . import dates as D
from .extract import PAY_AUTO_KW, PAY_MANUAL_KW

CAT_ORDER = {"서류": 0, "신청": 1, "납부": 2, "일정": 3, "준비물": 4, "복장": 5, "확인": 6}

NOTE_PAY_AUTO = "출금일 전 계좌 잔액 확인"
NOTE_PAY_MANUAL = "입금 후 확인증 보관"
URGENT_DAYS = 3
# 이름이 '…마감'·'…마감일'·'…마감 기한'으로 끝날 때만 이미 마감이라는 말이 있다고 본다(v1.11).
# '교실 바닥 마감재 교체 신청'처럼 '마감'이 다른 단어에 들어간 경우까지 걸러 '마감'을 잃지 않게 한다.
DEADLINE_TAIL_RE = re.compile(r"마감\s*(?:일|기한)?$")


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


def _day_before(date_iso: str) -> str:
    return (dt.date.fromisoformat(date_iso) - dt.timedelta(days=1)).isoformat()


def build(document: dict, base_date: str, max_cautions: int = 4) -> dict:
    events = document["deadlines"]
    items = document["items"]
    cautions = document["cautions"]
    # build(a, …)의 첫 인자는 해석 결과 전체다(문서 정보는 a["document"]).
    doc_meta = document.get("document") or {}
    links = doc_meta.get("links") or []
    accounts = doc_meta.get("accounts") or []
    base = dt.date.fromisoformat(base_date)

    sub = _earliest(events, ("submission",))
    app = _earliest(events, ("application", "change"))
    pay = _earliest(events, ("payment",))
    happening = _earliest(events, ("event", "ceremony"))
    last = max(events, key=_due_key) if events else None

    doc_due = sub or app or last
    pay_due = pay or sub or last
    # 준비물은 행사 당일이 아니라 '행사 전날'까지 챙긴다.
    prep_date: str | None = None
    prep_source: str | None = None
    if happening:
        prep_date = _day_before(happening["start"])
        prep_source = f"{happening['label']} 전날"
    elif last:
        prep_date = last["end"]
        prep_source = last["label"]

    rows: list[dict] = []

    for it in items:
        if it["category"] == "서류":
            due = doc_due
            note = "제출 기한까지 원본/스캔본 준비"
        elif it["category"] == "납부":
            due = pay_due
            note = NOTE_PAY_AUTO if _is_auto_pay(it) else NOTE_PAY_MANUAL
        elif it["category"] in ("준비물", "복장"):
            due = None
            note = "행사 전날 미리 챙기기"
        else:
            due = last
            note = ""
        if it["category"] in ("준비물", "복장"):
            due_date, due_time, due_source = prep_date, None, prep_source
        else:
            due_date, due_time = _due_of(due)
            due_source = due["label"] if due else None
        rows.append(
            {
                "label": it["label"],
                "category": it["category"],
                "required": it["required"],
                "due": due_date,
                "due_time": due_time,
                "due_source": due_source,
                "note": note,
                "source": it["source"],
            }
        )

    # 납부 항목에는 계좌 안내를 붙인다(원문 계좌 대신 끝자리 마스킹).
    if accounts:
        acc = accounts[0]
        label = ((acc.get("bank") or "") + " " + acc["masked"]).strip()
        for r in rows:
            if r["category"] == "납부":
                r["account"] = f"{label} (원문 계좌 확인)"

    for ev in events:
        if ev["kind"] in ("application", "change"):
            # '방과후 수강 신청'·'하원 시간 변경'처럼 사용자가 직접 해야 하는 신청·변경 마감도 할 일로 세운다.
            # 이름에 이미 '마감'이 들어 있으면('신청 마감') '마감 마감 확인'이 되지 않게 '확인'만 붙인다(v1.10).
            label = f"{ev['label']} 확인" if DEADLINE_TAIL_RE.search(ev["label"]) else f"{ev['label']} 마감 확인"
            rows.append(
                {
                    "label": label,
                    "category": "신청",
                    "required": True,
                    "due": ev["end"],
                    "due_time": ev["end_time"] or ev["start_time"],
                    "due_source": ev["label"],
                    "note": ev["kind_label"],
                    "source": ev["source"],
                }
            )

    # 온라인 신청 링크는 신청 항목에 붙이고, 신청 항목이 없으면 새로 하나 만든다.
    if links:
        link = links[0]
        target = next((r for r in rows if r["category"] == "신청"), None)
        if target is not None:
            target["link"] = link["url"]
            if "온라인 신청" not in (target.get("note") or ""):
                target["note"] = (
                    f"{target['note']} · 온라인 신청" if target.get("note") else "온라인 신청"
                )
        else:
            due = app or sub or last
            rows.append(
                {
                    "label": "신청 링크 접속",
                    "category": "신청",
                    "required": True,
                    "due": _due_of(due)[0],
                    "due_time": _due_of(due)[1],
                    "due_source": due["label"] if due else None,
                    "note": "온라인 신청",
                    "link": link["url"],
                    "source": {"line": link.get("line"), "quote": link["label"]},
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

    # 유의사항은 관련 행사일·마감에 붙여 '언제까지 지켜야 하는지'를 보이게 한다.
    confirm_due = happening or sub or app or last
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
        row = {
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
        if r.get("link"):
            row["link"] = r["link"]
        if r.get("account"):
            row["account"] = r["account"]
        out.append(row)

    counts = {}
    for r in out:
        counts[r["category"]] = counts.get(r["category"], 0) + 1

    urgent = [
        {
            "id": r["id"],
            "item": r["label"],
            "cat": r["category"],
            "due": r["due"],
            "due_time": r["due_time"],
            "d_day": r["d_day"],
        }
        for r in out
        if r["due_days"] is not None and 0 <= r["due_days"] <= URGENT_DAYS
    ]

    return {
        "base_date": base.isoformat(),
        "items": out,
        "counts": counts,
        "total": len(out),
        "earliest": out[0]["due"] if out else None,
        "urgent": urgent,
        "urgent_count": len(urgent),
    }
