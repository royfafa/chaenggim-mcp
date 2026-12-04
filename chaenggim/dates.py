"""한국어 안내문의 날짜·시간 표현을 ISO 8601(Asia/Seoul)로 정규화한다.

지원 표기
- 2026. 12. 9.(수) 09:00 ~ 15:30
- 2026년 12월 9일 / 2026-12-09 / 2026/12/09 / 12/9 / 12/09
- 12. 9.(수) / 12월 9일
- 12. 1.(화) 10:00 ~ 12. 20.(일) 18:00
- 2027. 1. 12.(화)부터 ... 2027. 2. 27.(토)까지
- 15시, 오후 3시 30분, 17:00까지
- 상대 날짜: 오늘·내일·모레·글피, 이번 주 금요일, 다음 주 월요일, 당일(문맥의 행사일)

연도가 없는 표기는 base_date 기준으로 추정한다(45일 넘게 과거면 다음 해).
상대 날짜는 base_date로부터 결정적으로 계산한다(실행 시각·요일과 무관).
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
    # 2026/12/09 (연도 있는 슬래시 표기)를 12/09보다 먼저 잡는다.
    r"|(?P<y3>20\d{2})\s*/\s*(?P<m5>\d{1,2})\s*/\s*(?P<d5>\d{1,2})(?!\d)"
    r"|(?<![\d./])(?P<m3>\d{1,2})\s*\.\s*(?P<d3>\d{1,2})\s*\.?(?!\d)"
    # 12/9 · 12/09 — '변경: 12/9 16:00까지' 같은 슬래시 날짜
    r"|(?<![\d/])(?P<m6>\d{1,2})\s*/\s*(?P<d6>\d{1,2})(?![\d/])"
    r"|(?<!\d)(?P<m4>\d{1,2})\s*월\s*(?P<d4>\d{1,2})\s*일?"
)

TIME_RE = re.compile(
    r"(?:(?P<ampm>오전|오후)\s*)?"
    r"(?:(?P<h1>\d{1,2})\s*:\s*(?P<mi1>\d{2})"
    r"|(?P<h2>\d{1,2})\s*시(?:\s*(?P<mi2>\d{1,2})\s*분)?)"
)

BLOCK_NEXT = re.compile(
    r"^\s*(?:배|%|％|명|건|억|천|호|쪽|[pP]\d|위|년|초|회|차|분|만|원|주|월)"
)
# '3개'처럼 숫자에 바로 붙은 '개'만 막는다('12/20 개학'의 개학은 일정이다).
BLOCK_UNIT_DAE = re.compile(r"^개")
# 번호 붙임 줄('10. 12월 보육료')처럼 숫자 뒤에 단위가 바로 붙는 경우는 날짜가 아니다.
NO_SPACE_UNIT = ("월", "주", "년", "일", "차")
WEEKDAY_AFTER = re.compile(r"\s*\(([월화수목금토일])\)")
RANGE_GAP = re.compile(r"[~∼\-–—]|부터")
SENTENCE_PUNCT = re.compile(r"[.;。]")

# --- 상대 날짜 -------------------------------------------------------------
# 기준일로부터의 일수 오프셋. 실행 시각이 아니라 base_date만 본다(결정적).
REL_OFFSET = {"오늘": 0, "금일": 0, "내일": 1, "명일": 1, "모레": 2, "글피": 3}
REL_RE = re.compile("|".join(sorted(REL_OFFSET, key=len, reverse=True)))

# '이번 주 금요일'·'다음 주 월요일'·'다다음 주 화요일'
# ('이번 주 수업'처럼 요일 글자가 다른 단어의 첫 글자인 경우를 잡지 않도록 '요일' 또는 괄호를 요구한다.)
WEEK_REL_RE = re.compile(
    r"(다다음\s*주|다음\s*주|이번\s*주)"
    r"\s*(?:\(\s*([월화수목금토일])\s*\)|([월화수목금토일])\s*요일)"
)
WEEK_SHIFT = {"이번주": 0, "다음주": 7, "다다음주": 14}

# '당일' — 문맥(같은 줄의 날짜 또는 직전 일정)의 날짜를 가리킨다.
SAME_DAY_RE = re.compile(r"당일")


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


def _token(start: int, end: int, line_no: int, date: dt.date, *, explicit: bool,
           stated_wd: str | None, relative: str | None) -> dict:
    return {
        "start": start,
        "end": end,
        "line": line_no,
        "date": date.isoformat(),
        "year_explicit": explicit,
        "stated_weekday": stated_wd,
        "weekday": weekday_of(date),
        "relative": relative,
    }


def find_tokens(line: str, line_no: int, base: dt.date) -> list[dict]:
    """한 줄에서 절대 날짜(2026. 12. 9 · 12/9 · 12월 9일) 토큰을 뽑는다."""
    out: list[dict] = []
    for m in DATE_RE.finditer(line):
        g = m.groupdict()
        explicit = True
        if g.get("y1"):
            y, mo, d = int(g["y1"]), int(g["m1"]), int(g["d1"])
        elif g.get("y2"):
            y, mo, d = int(g["y2"]), int(g["m2"]), int(g["d2"])
        elif g.get("y3"):
            y, mo, d = int(g["y3"]), int(g["m5"]), int(g["d5"])
        elif g.get("m3"):
            mo, d, y = int(g["m3"]), int(g["d3"]), None
            explicit = False
        elif g.get("m6"):
            mo, d, y = int(g["m6"]), int(g["d6"]), None
            explicit = False
        else:
            mo, d, y = int(g["m4"]), int(g["d4"]), None
            explicit = False

        if BLOCK_NEXT.match(line[m.end():]) or BLOCK_UNIT_DAE.match(line[m.end():]):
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

        out.append(_token(m.start(), m.end(), line_no, date, explicit=explicit,
                          stated_wd=stated_wd, relative=None))
    return out


def find_relative_tokens(line: str, line_no: int, base: dt.date,
                         same_day: dt.date | None = None) -> list[dict]:
    """한 줄에서 상대 날짜 토큰을 뽑는다(오늘·내일·이번 주 금요일·당일 …).

    same_day: '당일'이 가리킬 날짜(보통 같은 줄의 날짜 또는 직전 일정의 날짜).
    None이면 '당일'은 해석하지 않는다(추측하지 않는다).
    """
    out: list[dict] = []
    for m in REL_RE.finditer(line):
        word = m.group(0)
        d = base + dt.timedelta(days=REL_OFFSET[word])
        out.append(_token(m.start(), m.end(), line_no, d, explicit=True,
                          stated_wd=None, relative=word))
    for m in WEEK_REL_RE.finditer(line):
        rel = m.group(1).replace(" ", "")
        wd = m.group(2) or m.group(3)
        monday = base - dt.timedelta(days=base.weekday())
        d = monday + dt.timedelta(days=WEEK_SHIFT[rel] + WD_INDEX[wd])
        out.append(_token(m.start(), m.end(), line_no, d, explicit=True,
                          stated_wd=wd, relative=m.group(0).strip()))
    if same_day is not None:
        for m in SAME_DAY_RE.finditer(line):
            out.append(_token(m.start(), m.end(), line_no, same_day, explicit=True,
                              stated_wd=None, relative="당일"))
    out.sort(key=lambda t: t["start"])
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


def past_relative_note(base: dt.date, rows: list[tuple[str, str]]) -> str | None:
    """상대 날짜('이번 주 금요일'·'당일' 등)가 기준일보다 과거로 계산된 경우의 안내 문구.

    기준일이 토요일이면 '이번 주 금요일'은 이미 지난 날이 된다. 계산이 틀린 것은 아니지만
    사용자가 다른 주를 뜻했을 수 있으므로 경고로 남겨 원문을 확인하게 한다.
    """
    past = [(label, date_iso) for label, date_iso in rows if date_iso and date_iso < base.isoformat()]
    if not past:
        return None
    head = ", ".join(f"{label}({date_iso})" for label, date_iso in past[:3])
    more = f" 외 {len(past) - 3}건" if len(past) > 3 else ""
    return (
        f"상대 날짜가 기준일({base.isoformat()})보다 앞선 과거로 계산되었습니다: {head}{more} — "
        "'이번 주'가 이미 지난 날을 가리키는지 원문과 기준일을 확인해 주세요"
    )
