"""이전 안내문 · 새 안내문 비교(diff_notices).

두 안내문을 각각 해석한 뒤 다음을 비교한다.
- 일정: 추가 / 삭제 / 날짜·시간 변경 (같은 일정인데 날짜만 바뀐 경우도 '변경'으로 묶는다)
- 납부: 금액 변경 / 항목 추가·삭제
- 준비물·복장: 추가 / 삭제
- 제출서류: 추가 / 삭제

같은 두 문서를 넣으면 언제 실행해도 같은 결과가 나온다(무작위·현재시각 미사용).
표준 라이브러리(difflib 포함)만 쓴다.
"""

from __future__ import annotations

import difflib
import re

from . import util

FUZZY_MIN = 0.75
KIND_BONUS = 0.15


def _norm_label(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", s or "")


def _pay_key(label: str) -> str:
    """금액 표기를 걷어낸 납부 항목 이름. '보육료 320,000원' → '보육료'."""
    s = re.sub(r"[0-9][0-9,\s]*(?:만\s*)?원", "", label or "")
    s = re.sub(r"20\d{2}[.\s]*\d{1,2}[.\s]*\d{1,2}", "", s)
    return _norm_label(s)


def _match_events(old: list[dict], new: list[dict]) -> tuple[list[tuple[int, int]], list[int], list[int]]:
    pairs: list[tuple[int, int]] = []
    used_old: set[int] = set()
    used_new: set[int] = set()

    # 1) 이름이 같은 일정 먼저
    for i, o in enumerate(old):
        key = _norm_label(o["label"])
        for j, n in enumerate(new):
            if j in used_new:
                continue
            if _norm_label(n["label"]) == key:
                pairs.append((i, j))
                used_old.add(i)
                used_new.add(j)
                break

    # 2) 이름이 조금 달라도 같은 일정으로 볼 수 있으면(날짜만 바뀐 경우) 변경으로 묶는다
    for i, o in enumerate(old):
        if i in used_old:
            continue
        best_j, best_ratio = None, 0.0
        for j, n in enumerate(new):
            if j in used_new:
                continue
            ratio = difflib.SequenceMatcher(None, _norm_label(o["label"]), _norm_label(n["label"])).ratio()
            if o["kind"] == n["kind"]:
                ratio += KIND_BONUS
            if ratio > best_ratio:
                best_j, best_ratio = j, ratio
        if best_j is not None and best_ratio >= FUZZY_MIN:
            pairs.append((i, best_j))
            used_old.add(i)
            used_new.add(best_j)

    pairs.sort()
    left_old = [i for i in range(len(old)) if i not in used_old]
    left_new = [j for j in range(len(new)) if j not in used_new]
    return pairs, left_old, left_new


def _event_row(ev: dict) -> dict:
    row = {"label": ev["label"], "kind": ev["kind_label"], "when": util.when_text(ev)}
    if ev["is_deadline"]:
        row["deadline"] = True
    if ev.get("recurrence"):
        row["repeat"] = ev["recurrence"].get("text") or "반복"
        if ev["recurrence"].get("until"):
            row["until"] = ev["recurrence"]["until"]
    return row


def _recurrence_text(ev: dict) -> str:
    return ((ev.get("recurrence") or {}).get("text") or "").strip()


def _event_changes(o: dict, n: dict) -> list[str]:
    changes: list[str] = []
    o_rec, n_rec = _recurrence_text(o), _recurrence_text(n)
    if o_rec or n_rec:
        # '매주 화' → '매주 목'은 시작일만 하루 달라진 것이 아니라 반복 요일이 바뀐 것이다.
        if o_rec != n_rec:
            changes.append(f"반복 요일 변경 {o_rec or '반복 없음'} → {n_rec or '반복 없음'}")
        elif o["start"] != n["start"]:
            changes.append(f"날짜 {o['start']} → {n['start']}")
        elif o["end"] != n["end"]:
            changes.append(f"종료일 {o['end']} → {n['end']}")
        if o_rec == n_rec:
            o_until = (o.get("recurrence") or {}).get("until")
            n_until = (n.get("recurrence") or {}).get("until")
            if o_until != n_until:
                changes.append(f"반복 종료일 {o_until or '없음'} → {n_until or '없음'}")
    else:
        if o["start"] != n["start"]:
            changes.append(f"날짜 {o['start']} → {n['start']}")
        elif o["end"] != n["end"]:
            changes.append(f"종료일 {o['end']} → {n['end']}")
    if (o["start_time"], o["end_time"]) != (n["start_time"], n["end_time"]):
        before = o["start_time"] or "시간없음"
        if o["end_time"] and o["end_time"] != o["start_time"]:
            before += f"~{o['end_time']}"
        after = n["start_time"] or "시간없음"
        if n["end_time"] and n["end_time"] != n["start_time"]:
            after += f"~{n['end_time']}"
        changes.append(f"시간 {before} → {after}")
    if o["kind"] != n["kind"]:
        changes.append(f"종류 {o['kind_label']} → {n['kind_label']}")
    if o["is_deadline"] != n["is_deadline"]:
        changes.append("마감 표시 " + ("생김" if n["is_deadline"] else "없어짐"))
    return changes


def _items_of(document: dict, category: str) -> list[dict]:
    return [it for it in document["items"] if it["category"] == category]


def _compare_items(old: list[dict], new: list[dict], key) -> dict:
    old_map: dict[str, dict] = {}
    new_map: dict[str, dict] = {}
    for it in old:
        old_map.setdefault(key(it["label"]), it)
    for it in new:
        new_map.setdefault(key(it["label"]), it)
    added = [new_map[k]["label"] for k in new_map if k not in old_map]
    removed = [old_map[k]["label"] for k in old_map if k not in new_map]
    return {"added": added, "removed": removed}


def _compare_amounts(old: list[dict], new: list[dict]) -> dict:
    old_map: dict[str, dict] = {}
    new_map: dict[str, dict] = {}
    for it in old:
        old_map.setdefault(_pay_key(it["label"]), it)
    for it in new:
        new_map.setdefault(_pay_key(it["label"]), it)
    changed, added, removed = [], [], []
    for k, n in new_map.items():
        o = old_map.get(k)
        if o is None:
            added.append(n["label"])
            continue
        if (o.get("amount"), o.get("pay_method")) != (n.get("amount"), n.get("pay_method")):
            row = {"label": _pay_name(n["label"]), "before": _money(o.get("amount")), "after": _money(n.get("amount"))}
            if (o.get("pay_method") or None) != (n.get("pay_method") or None):
                row["method"] = f"{_method_kr(o.get('pay_method'))} → {_method_kr(n.get('pay_method'))}"
            changed.append(row)
    for k, o in old_map.items():
        if k not in new_map:
            removed.append(o["label"])
    return {"changed": changed, "added": added, "removed": removed}


def _compare_venue(old: str, new: str) -> dict:
    """집결/행사 장소 변경. 바뀐 장소는 화면에 그대로 보여 준다."""
    a, b = (old or "").strip(), (new or "").strip()
    if a == b:
        return {"changed": None, "added": None, "removed": None}
    if not a:
        return {"changed": None, "added": b, "removed": None}
    if not b:
        return {"changed": None, "added": None, "removed": a}
    return {"changed": {"before": a, "after": b}, "added": None, "removed": None}


def _compare_cautions(old: list[str], new: list[str]) -> dict:
    """유의사항(우천·취소 규정 등) 추가·삭제·변경. 날짜만 달라진 줄도 '변경'으로 묶는다."""
    used_old: set[int] = set()
    used_new: set[int] = set()
    for i, o in enumerate(old):
        key = _norm_label(o)
        for j, n in enumerate(new):
            if j in used_new:
                continue
            if _norm_label(n) == key:
                used_old.add(i)
                used_new.add(j)
                break
    changed = []
    for i, o in enumerate(old):
        if i in used_old:
            continue
        best_j, best_ratio = None, 0.0
        for j, n in enumerate(new):
            if j in used_new:
                continue
            ratio = difflib.SequenceMatcher(None, _norm_label(o), _norm_label(n)).ratio()
            if ratio > best_ratio:
                best_j, best_ratio = j, ratio
        if best_j is not None and best_ratio >= 0.65:
            changed.append({"before": o, "after": new[best_j]})
            used_old.add(i)
            used_new.add(best_j)
    return {
        "added": [n for j, n in enumerate(new) if j not in used_new],
        "removed": [o for i, o in enumerate(old) if i not in used_old],
        "changed": changed,
    }


def _money(amount) -> str:
    return f"{amount:,}원" if isinstance(amount, int) else "-"


def _pay_name(label: str) -> str:
    """'12월 보육료 320,000원' → '12월 보육료'. 금액은 before/after로 따로 보여 준다."""
    s = re.sub(r"[0-9][0-9,\s]*(?:만\s*)?원", "", label or "")
    return re.sub(r"\s{2,}", " ", s).strip() or (label or "납부")


def _method_kr(method) -> str:
    return {"auto": "자동 출금", "manual": "직접 입금"}.get(method, "표기 없음")


def _summary(events_changed: list[dict], events_added: list[dict], events_removed: list[dict],
             payments: dict, supplies: dict, documents: dict,
             venue: dict | None = None, cautions: dict | None = None,
             gathering: dict | None = None) -> str:
    venue = venue or {"changed": None, "added": None, "removed": None}
    gathering = gathering or {"changed": None, "added": None, "removed": None}
    cautions = cautions or {"changed": [], "added": [], "removed": []}
    lines: list[str] = []
    if events_added:
        lines.append("일정 추가 " + ", ".join(e["label"] for e in events_added[:3]))
    if events_removed:
        lines.append("일정 삭제 " + ", ".join(e["label"] for e in events_removed[:3]))
    for ev in events_changed[:3]:
        lines.append(f"일정 변경 {ev['label']}({', '.join(ev['changes'])})")
    if venue["changed"]:
        lines.append(f"장소 변경 {venue['changed']['before']} → {venue['changed']['after']}")
    elif venue["added"]:
        lines.append(f"장소 추가 {venue['added']}")
    elif venue["removed"]:
        lines.append(f"장소 삭제 {venue['removed']}")
    if gathering["changed"]:
        lines.append(f"집결 장소 변경 {gathering['changed']['before']} → {gathering['changed']['after']}")
    elif gathering["added"]:
        lines.append(f"집결 장소 추가 {gathering['added']}")
    elif gathering["removed"]:
        lines.append(f"집결 장소 삭제 {gathering['removed']}")
    for pay in payments["changed"][:3]:
        extra = f" · {pay['method']}" if pay.get("method") else ""
        lines.append(f"납부 변경 {pay['label']} {pay['before']} → {pay['after']}{extra}")
    if payments["added"]:
        lines.append("납부 추가 " + ", ".join(payments["added"][:3]))
    if payments["removed"]:
        lines.append("납부 삭제 " + ", ".join(payments["removed"][:3]))
    for c in cautions["changed"][:2]:
        lines.append(f"유의사항 변경 {_cut(c['before'])} → {_cut(c['after'])}")
    if cautions["added"]:
        lines.append("유의사항 추가 " + ", ".join(_cut(c) for c in cautions["added"][:2]))
    if cautions["removed"]:
        lines.append("유의사항 삭제 " + ", ".join(_cut(c) for c in cautions["removed"][:2]))
    if supplies["added"]:
        lines.append("준비물 추가 " + ", ".join(supplies["added"][:4]))
    if supplies["removed"]:
        lines.append("준비물 삭제 " + ", ".join(supplies["removed"][:4]))
    if documents["added"]:
        lines.append("서류 추가 " + ", ".join(documents["added"][:4]))
    if documents["removed"]:
        lines.append("서류 삭제 " + ", ".join(documents["removed"][:4]))
    if not lines:
        return "두 안내문에서 챙길 일정·장소·유의사항·납부·준비물·서류 변경을 찾지 못했습니다."
    count = _count(events_changed, events_added, events_removed, payments, supplies, documents, venue, cautions, gathering)
    return f"달라진 점 {count}가지 — " + " / ".join(lines)


def _cut(text: str, limit: int = 40) -> str:
    s = (text or "").strip()
    return s if len(s) <= limit else s[:limit].rstrip() + "…"


def _count(events_changed, events_added, events_removed, payments, supplies, documents,
           venue: dict, cautions: dict, gathering: dict | None = None) -> int:
    gathering = gathering or {"changed": None, "added": None, "removed": None}
    venue_n = 1 if (venue["changed"] or venue["added"] or venue["removed"]) else 0
    gathering_n = 1 if (gathering["changed"] or gathering["added"] or gathering["removed"]) else 0
    return (
        len(events_added) + len(events_removed) + len(events_changed)
        + len(payments["changed"]) + len(payments["added"]) + len(payments["removed"])
        + len(supplies["added"]) + len(supplies["removed"])
        + len(documents["added"]) + len(documents["removed"])
        + venue_n
        + gathering_n
        + len(cautions["changed"]) + len(cautions["added"]) + len(cautions["removed"])
    )


def compare(old_doc: dict, new_doc: dict) -> dict:
    old_events, new_events = old_doc["deadlines"], new_doc["deadlines"]
    pairs, left_old, left_new = _match_events(old_events, new_events)

    changed = []
    for i, j in pairs:
        changes = _event_changes(old_events[i], new_events[j])
        if changes:
            changed.append({"label": new_events[j]["label"], "changes": changes})
    added = [_event_row(new_events[j]) for j in left_new]
    removed = [_event_row(old_events[i]) for i in left_old]

    payments = _compare_amounts(_items_of(old_doc, "납부"), _items_of(new_doc, "납부"))
    supplies = _compare_items(
        [it for it in old_doc["items"] if it["category"] in ("준비물", "복장")],
        [it for it in new_doc["items"] if it["category"] in ("준비물", "복장")],
        _norm_label,
    )
    documents = _compare_items(_items_of(old_doc, "서류"), _items_of(new_doc, "서류"), _norm_label)
    venue = _compare_venue(old_doc["document"].get("venue", ""), new_doc["document"].get("venue", ""))
    gathering = _compare_venue(
        old_doc["document"].get("gathering", ""), new_doc["document"].get("gathering", "")
    )
    cautions = _compare_cautions(old_doc.get("cautions") or [], new_doc.get("cautions") or [])

    count = _count(changed, added, removed, payments, supplies, documents, venue, cautions, gathering)
    return {
        "change_count": count,
        "summary": _summary(changed, added, removed, payments, supplies, documents, venue, cautions, gathering),
        "events": {"added": added, "removed": removed, "changed": changed},
        "payments": payments,
        "supplies": supplies,
        "documents": documents,
        "venue": venue,
        "gathering": gathering,
        "cautions": cautions,
        "same_event_count": len(pairs) - len(changed),
        "titles": {"before": old_doc["document"]["title"], "after": new_doc["document"]["title"]},
    }
