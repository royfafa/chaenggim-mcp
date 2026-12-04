"""한국어 안내문의 날짜·시간 표현을 ISO 8601(Asia/Seoul)로 정규화한다.

지원 표기
- 2026. 12. 9.(수) 09:00 ~ 15:30
- 2026년 12월 9일 / 2026-12-09 / 12. 9.(수) / 12월 9일
- 12. 1.(화) 10:00 ~ 12. 20.(일) 18:00
- 2027. 1. 12.(화)부터 ... 2027. 2. 27.(토)까지
- 15시, 오후 3시 30분, 17:00까지

연도가 없는 표기는 base_date 기준으로 추정한다(45일 넘게 과거면 다음 해).
"""

from __future__ import annotations

import datetime as dt
import re

WD_CHARS = "월화수목금토일"
WD_INDEX = {c: i for i, c in enumerate(WD_CHARS)}
MONTH_DAYS = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]

DATE_RE = re.compile(
    r"(?P<y1>20\d{2})\s*[.년]\s*(?P<m1>\d{1,2})\s*[.월]\s*(?P<d1>\d{1,2})\s*일?\s*\.?"
    r"|(?P<y2>20\d{2})-(?P<m2>\d{1,2})-(?P<d2>\d{1,2})\s*\.?"
    r"|(?<![\d.])(?P<m3>\d{1,2})\s*\.\s*(?P<d3>\d{1,2})\s*\.?(?!\d)"
    r"|(?<![\d])(?P<m4>\d{1,2})\s*월\s*(?P<d4>\d{1,2})\s*일?"
)

TIME_RE = re.compile(
    r"(?:(?P<ampm>오전|오후)\s*)?"
    r"(?:(?P<h1>\d{1,2})\s*:\s*(?P<mi1>\d{2})"
    r"|(?P<h2>\d{1,2})\s*시(?:\s*(?P<mi2>\d{1,2})\s*분)?)"
)

BLOCK_NEXT = re.compile(
    r"^\s*(?:배|%|％|명|개|건|억|천|호|쪽|[pP]\d|위|년|초|회|차|분|만|원|주|월)"
)
# 번호 붙임 줄('10. 12월 보육료')처럼 숫자 뒤에 단위가 바로 붙는 경우는 날짜가 아니다.
NO_SPACE_UNIT = ("월", "주", "년", "일", "차")
WEEKDAY_AFTER = re.compile(r"\s*\(([월화수목금토일])\)")
RANGE_GAP = re.compile(r"[~∼\-–—]|부터")
SENTENCE_PUNCT = re.compile(r"[.;。]")


def is_leap(y: int) -> bool:
    return y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)


def valid_date(y: int, m: int, d: int) -> bool:
    if not (1 <= m <= 12 and 1 <= d <= 31):
        return False
    if m == 2 and d == 29:
        return is_leap(y)
    return d <= MONTH_DAYS[m - 1]


def weekday_of(date: dt.date) -> str:
    return WD_CHARS[date.weekday()]


def find_tokens(line: str, line_no: int, base: dt.date) -> list[dict]:
    """한 줄에서 날짜 토큰을 뽑는다(위치·정규화 결과·요일 표기 포함)."""
    out: list[dict] = []
    for m in DATE_RE.finditer(line):
        g = m.groupdict()
        explicit = True
        if g.get("y1"):
            y, mo, d = int(g["y1"]), int(g["m1"]), int(g["d1"])
        elif g.get("y2"):
            y, mo, d = int(g["y2"]), int(g["m2"]), int(g["d2"])
        elif g.get("m3"):
            mo, d, y = int(g["m3"]), int(g["d3"]), None
            explicit = False
        else:
            mo, d, y = int(g["m4"]), int(g["d4"]), None
            explicit = False

        if BLOCK_NEXT.match(line[m.end():]):
            continue
        if line[m.end():m.end() + 1] in NO_SPACE_UNIT:
            continue
        if y is None:
            y = base.year
            if not valid_date(y, mo, d):
                continue
            probe = dt.date(y, mo, d)
            if (base - probe).days > 45:
                y += 1
        if not valid_date(y, mo, d):
            continue
        try:
            date = dt.date(y, mo, d)
        except ValueError:
            continue

        stated_wd = None
        wm = WEEKDAY_AFTER.match(line[m.end():m.end() + 6])
        if wm:
            stated_wd = wm.group(1)

        out.append(
            {
                "start": m.start(),
                "end": m.end(),
                "line": line_no,
                "date": date.isoformat(),
                "year_explicit": explicit,
                "stated_weekday": stated_wd,
                "weekday": weekday_of(date),
            }
        )
    return out


def times_in(segment: str) -> list[dict]:
    out: list[dict] = []
    for m in TIME_RE.finditer(segment):
        g = m.groupdict()
        if g["h1"]:
            h, mi = int(g["h1"]), int(g["mi1"])
        else:
            h, mi = int(g["h2"]), int(g["mi2"] or 0)
        ampm = g["ampm"]
        if ampm == "오후" and h < 12:
            h += 12
        if ampm == "오전" and h == 12:
            h = 0
        if 0 <= h <= 23 and 0 <= mi <= 59:
            out.append({"h": h, "m": mi, "start": m.start(), "end": m.end()})
    return out


def hhmm(t: dict | None) -> str | None:
    if not t:
        return None
    return f"{t['h']:02d}:{t['m']:02d}"


def d_day(base: dt.date, date_iso: str) -> dict:
    target = dt.date.fromisoformat(date_iso)
    diff = (target - base).days
    if diff > 0:
        label = f"D-{diff}"
    elif diff == 0:
        label = "D-DAY"
    else:
        label = f"D+{abs(diff)}"
    return {"days": diff, "label": label, "urgent": 0 <= diff <= 3}
