"""문서 해석: 유형·제목·발신·일정·준비물·서류·자격·주의·문의 추출.

모든 판단은 규칙(정규식 + 키워드 + 문서 구조)이며, 같은 입력에는 같은 결과를 낸다.
"""

from __future__ import annotations

import datetime as dt
import re

from . import util
from . import dates as D
from .dates import DATE_RE, RANGE_GAP, SENTENCE_PUNCT

KIND_ORDER = {
    "application": 0,
    "change": 0.5,
    "submission": 1,
    "payment": 2,
    "review": 3,
    "result": 4,
    "ceremony": 5,
    "briefing": 6,
    "event": 7,
    "reserve": 7.5,
    "class": 8,
    "opening": 9,
    "other": 10,
}

KIND_LABEL = {
    "application": "신청·접수",
    "change": "변경",
    "submission": "제출·마감",
    "payment": "납부",
    "review": "심사",
    "result": "결과 발표",
    "ceremony": "행사·시상식",
    "briefing": "설명회",
    "event": "행사",
    "reserve": "예비일",
    "class": "수업",
    "opening": "시작",
    "other": "일정",
}

KIND_RULES = [
    (
        "payment",
        (
            "참가비", "회비", "납부", "입금", "자부담", "스쿨뱅킹", "자동이체",
            "출금", "CMS", "보육료", "급식비", "수익자부담", "수익자 부담", "방과후수업료",
        ),
    ),
    ("application", ("신청", "접수", "응모")),
    # '하원 시간 변경: 12/9 16:00까지'처럼 신청·제출 글자 없이 변경만 적힌 줄도
    # 지켜야 하는 마감(변경 신청 마감)으로 본다.
    ("change", ("변경",)),
    ("submission", ("제출", "마감", "기한", "회신", "동의서 제출")),
    ("result", ("발표", "합격", "선정 결과", "당선")),
    ("review", ("심사", "평가", "심의")),
    ("ceremony", ("시상식", "시상", "입학식", "수료식", "졸업식")),
    ("briefing", ("설명회", "오리엔테이션", "간담회", "학부모총회", "학부모회")),
    (
        "event",
        (
            "현장학습", "현장체험학습", "교외체험학습", "체험학습", "수련회", "수학여행",
            "행사", "체험", "견학", "소풍", "운동회", "축제", "발표회", "재량휴업", "개최",
            # '학부모 상담 주간'은 설명회보다 행사로 보는 것이 자연스럽다.
            "상담 주간", "상담주간",
        ),
    ),
    ("class", ("수업", "개강", "등원", "하원", "등교", "하교", "방과후", "돌봄", "보강")),
    ("opening", ("오픈", "개시", "착수", "시작", "시행", "개학")),
]

ALIAS_LABELS = {"일시", "날짜", "때", "기간", "일정", "행사 일시", "개최 일시", "개최일"}

# 마감만 적힌 줄('신청 마감: 12/2 17:00')은 무엇에 대한 마감인지 문맥 이름을 붙인다(v1.10).
# 대상을 이미 담은 이름('참가 신청 마감'·'수강 신청 마감')은 여기에 걸리지 않는다.
GENERIC_DEADLINE_RE = re.compile(r"^(?:(신청|접수|제출|응모)\s*)?마감(?:일|기한)?$")
# 문맥 이름에서 걷어 낼 꼬리말('…안내' → '…', '…알림장' → '…')
CONTEXT_SUFFIX_RE = re.compile(r"\s*(?:안내문|안내|공고문|공고|알림장|요강|가정통신문|운영|계획)$")
# 문장·설명 줄은 소제목으로 쓰지 않는다('…해 주세요.'·'…입니다.')
CONTEXT_SENTENCE_RE = re.compile(r"(습니다|합니다|주세요|하세요|입니다|드립니다|바랍니다)[.。]?$")
# 목록의 종류만 적은 소제목('준비물'·'유의사항'·'안내')은 무엇에 대한 마감인지 알려 주지 않으므로
# 문맥으로 쓰지 않는다(v1.11). 예: 제목 → '준비물' → '- 물통' → '신청 마감: 12/10'
CONTEXT_SECTION_RE = re.compile(
    r"^(?:준비물|지참물|준비물 목록|제출서류|제출 서류|구비서류|구비 서류|유의사항|주의사항|"
    r"안내사항|참고사항|알림사항|신청 방법|신청방법|접수 방법|접수방법|일정|장소|대상|복장|납부|"
    r"문의|기타|안내|알림|참고)$"
)
# '※ 우천 시 연기'·'☞ 문의처'처럼 참고 표시로 시작하는 줄은 소제목이 아니라 덧붙인 안내다(v1.12).
CONTEXT_NOTE_START = ("※", "☞")
# '실내화, 물통, 세면도구'처럼 쉼표로 나열한 줄은 목록이지 소제목이 아니다(v1.12).
CONTEXT_LIST_RE = re.compile(r"[,，、]")
# '○○초등학교 학부모 상담'의 '○○'는 글머리표가 아니라 기관 이름 자리표시자다(v1.12).
ORG_PLACEHOLDER_RE = re.compile(
    r"^○+[가-힣A-Za-z]{0,8}(?:초등학교|중학교|고등학교|유치원|어린이집|시청|구청|군청|"
    r"문화재단|재단|공단|문화원|센터|협회|진흥원)"
)
# 같은 줄 앞문장을 끊는 문장 끝 — 숫자 뒤 마침표('2026. 12. 10.')는 날짜 표기라 끊지 않는다(v1.12).
# 다만 시각 뒤 마침표('… 15:00. 신청 마감: …')는 문장 끝으로 본다(v1.12 보완).
PRE_SENT_END_RE = re.compile(
    r"(?:(?<=\d\d:\d\d)|(?<=\d:\d\d))[.。;](?:\s+|$)|(?<![0-9])[.。;](?:\s+|$)"
)
# 서술 문장에서 대상 이름만 뽑는다('겨울방학 독서교실을 운영합니다' → '겨울방학 독서교실')(v1.12).
# 대상을 밝히는 동사만 본다. '상담은 희망자에 한해 진행합니다'처럼 조건 설명은 잡지 않는다.
SENTENCE_TOPIC_RE = re.compile(
    r"^(?P<np>[가-힣A-Za-z0-9○ ]{2,24}?)(?:을|를|이|가)\s+"
    r"(?:운영|실시|진행|개최|모집|시행|마련|접수|진행하오니|운영하오니|실시하오니)"
)
# 기관 이름으로 시작하는 소제목은 기관을 걷어 내고 대상만 남긴다('○○초등학교 학부모 상담' → '학부모 상담').
CONTEXT_ORG_RE = re.compile(
    r"^(?:[○가-힣A-Za-z]{2,10}(?:초등학교|중학교|고등학교|유치원|어린이집|시청|구청|군청|"
    r"문화재단|재단|공단|문화원|센터|협회|진흥원))\s+"
)

PREP_KW = (
    "준비물", "지참", "가져올", "준비해", "소지품", "챙길",
    "학습준비물", "낮잠이불", "실내화", "물통", "체험학습 준비물",
)
DOC_KW = (
    "제출서류", "제출 서류", "구비서류", "구비 서류", "제출물", "첨부", "증빙",
    "회신서", "동의서", "신청서", "의뢰서", "조사서", "확인서",
)
PAY_KW = (
    "참가비", "회비", "납부", "입금", "자부담",
    "스쿨뱅킹", "자동이체", "CMS", "출금", "보육료", "급식비",
    "수익자부담경비", "수익자 부담경비", "수익자부담", "방과후수업료", "현장학습비", "체험학습비",
)
DRESS_KW = ("복장", "체육복", "교복")
# 장소: 행사(모임) 장소와 집결 장소는 다른 곳일 수 있어 따로 잡는다.
VENUE_HEAD_KW = ("장소", "행사장", "개최지", "답사지")
GATHER_HEAD_KW = ("집결", "집합", "출발 장소", "탑승 장소", "모임 장소")
# 납부 방식: 자동으로 빠져나가는지(스쿨뱅킹·CMS), 직접 넣는지(계좌이체·현금)
PAY_AUTO_KW = ("스쿨뱅킹", "자동이체", "CMS", "출금", "자동 출금")
PAY_MANUAL_KW = ("계좌이체", "무통장", "입금", "현금", "카드 결제")
ITEM_FLAG_REQUIRED = ("필수", "반드시", "1부", "빠짐없이", "지참")
CAUTION_KW = (
    "주의", "유의", "불가", "제외", "실격", "취소", "미비", "허위",
    "미제출", "어렵", "지연", "순연", "금지", "반드시",
)
ELIG_KW = (
    "대상", "자격", "누구나", "이상", "이하", "거주", "재학", "학부모", "원아",
    "학생", "보호자", "학급",
)

HEAD_BOX = tuple("□■▶【")
BULLET_START = tuple(util.BULLET_CHARS)

# 우천 순연·대체일은 '행사'가 아니라 '예비일'로 구분한다.
RESERVE_KW = ("순연", "예비일", "대체 휴일", "대체일")
# 주의·유의 문장 안의 상대 날짜('당일 오전 10시까지')는 일정이 아니라 조건 설명이다.
CAUTION_LINE_RE = re.compile(r"주의|유의|우천|순연|변경됩니다|바뀝니다|알려 ?주세요|불가|어렵|취소|금지|미제출|삼가")
# 상대 날짜가 일정으로 성립하려면 마감·행동을 뜻하는 말이 같은 줄에 있어야 한다.
REL_ACTION_RE = re.compile(r"까지|신청|제출|납부|변경|마감|회신|방문|참석|접수|모임|수업|행사|보고|등록|개최")

# 날짜 토큰 뒤에 붙는 조사·요일 표기(라벨 앞에서 걷어낸다).
LEAD_PARTICLE_RE = re.compile(r"^\s*(?:까지는|부터는|까지|부터|에는|으로|로|에|서)\s*")
WEEKDAY_WORD_RE = re.compile(r"^\s*\(?[월화수목금토일]\)?\s*요일?")
LEAD_TIME_RE = re.compile(r"^\s*\d{1,2}\s*:\s*\d{2}(?:\s*[~∼\-–—]\s*\d{1,2}\s*:\s*\d{2})?")

# --- 반복 일정(RRULE) -------------------------------------------------------
# 명확한 표기만 잡는다: '매주 화·목', '매주 화요일·목요일', '매주 월요일, 수요일',
# '격주 금요일', '매월 15일'. '매주 중 한 번'·'매달 초'처럼 요일·일자가 분명하지 않은
# 서술은 반복으로 보지 않는다.
WD_CODES = {"월": "MO", "화": "TU", "수": "WE", "목": "TH", "금": "FR", "토": "SA", "일": "SU"}
WD_INDEX = {c: i for i, c in enumerate("월화수목금토일")}
REC_WEEKLY_RE = re.compile(
    r"(?P<every>매주|격주)\s*"
    # 요일마다 '요일'을 붙여 쓴 표기('화요일·목요일')와 줄임 표기('화·목')를 모두 받는다.
    r"(?P<days>[월화수목금토일](?:\s*요일)?(?:\s*[·,、/]\s*[월화수목금토일](?:\s*요일)?)*)"
    r"(?=\s|$|[,.)])"
)
REC_MONTHLY_RE = re.compile(r"(?:매월|매달)\s*(?P<dom>\d{1,2})\s*일(?=\s|$|[,.)])")
# '매주 수요일 급식 없음'·'매주 금요일 휴무'·'매주 화요일 미운영'처럼 안내·부정을 적은 줄은
# 지켜야 할 일정이 아니므로 반복 일정에서 뺀다.
# 다만 괄호 안 부연('별도 준비물 없음')은 그 주기의 서술이 아니므로 밖에서 판단한다(v1.8).
REC_NEGATIVE_RE = re.compile(r"없음|없습니다|없어요|휴무|휴강|미운영|미실시|운영하지\s*않|급식\s*없|수업\s*없")
# 괄호(소괄호·대괄호·중괄호·전각 괄호) 안 부연. 겹친 괄호는 안쪽부터 지운다.
PAREN_NOTE_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}|（[^（）]*）")
# 문장 경계(마침표·세미콜론) — 같은 문장 안의 서술만 본다.
CLAUSE_RE = re.compile(r"[^.;。]+")
# '~까지'만 적힌 반복: 날짜 하나 뒤에 '까지'가 바로 오는 표기.
UNTIL_TAIL_RE = re.compile(r"^\s*(?:까지|까지입니다|까지임|까지로)")
# 문장 경계 — 한 줄에 여러 문장이 이어질 때 문장을 가르는 표기(v1.9).
SENT_BOUNDARY = re.compile(r"[.;。]")
# 문장형 마감의 일정 이름에서 걷어 낼 꼬리말('참가신청은' → '참가신청', '신청하세요' → '신청')
PARTICLE_TAIL_RE = re.compile(r"(?:은|는|이|가|을|를|도|만|께|에는|에서)$")
POLITE_TAIL_RE = re.compile(r"\s*(?:하세요|하십시오|하시오|해\s*주세요|해주세요|바랍니다|합니다|주세요)$")


def find_recurrence(line: str) -> dict | None:
    """한 줄의 반복 표기를 RRULE로 바꾼다(매주·격주+요일, 매월+일자만).

    반환: {"freq", "interval", "days"(한글 요일 목록), "by_month_day",
          "rrule", "text"(화면 표기), "match"(줄 안 위치)}
    """
    m = REC_MONTHLY_RE.search(line)
    if m:
        day = int(m.group("dom"))
        if 1 <= day <= 31:
            return {
                "freq": "MONTHLY",
                "interval": 1,
                "days": [],
                "by_month_day": day,
                "rrule": f"FREQ=MONTHLY;BYMONTHDAY={day}",
                "text": f"매월 {day}일",
                "match": (m.start(), m.end()),
            }
    m = REC_WEEKLY_RE.search(line)
    if not m:
        return None
    days, seen = [], set()
    # '화요일·목요일'처럼 풀어 쓴 표기는 '요일'을 걷어 낸 뒤 요일 글자만 센다.
    # ('요일'의 '일'을 일요일로 세지 않게 한다.)
    for d in re.findall(r"[월화수목금토일]", m.group("days").replace("요일", "")):
        if d not in seen:
            seen.add(d)
            days.append(d)
    if not days:
        return None
    interval = 2 if m.group("every") == "격주" else 1
    byday = ",".join(WD_CODES[d] for d in days)
    rrule = f"FREQ=WEEKLY;" + ("INTERVAL=2;" if interval == 2 else "") + f"BYDAY={byday}"
    day_word = "·".join(days) + ("요일" if len(days) == 1 else "")
    return {
        "freq": "WEEKLY",
        "interval": interval,
        "days": days,
        "by_month_day": None,
        "rrule": rrule,
        "text": ("격주 " if interval == 2 else "매주 ") + day_word,
        "match": (m.start(), m.end()),
    }


def _without_paren_notes(line: str) -> str:
    """괄호 안 부연을 걷어 낸 본문.

    '매주 수요일 체육 수업 (별도 준비물 없음)' → '매주 수요일 체육 수업' —
    괄호 안 '없음'은 그 주기의 서술이 아니므로 일정을 걸러내지 않는다(v1.8).
    """
    s = line
    while True:
        stripped = PAREN_NOTE_RE.sub(" ", s)
        if stripped == s:
            return s
        s = stripped


def is_negative_notice(line: str) -> bool:
    """반복 표기가 있어도 일정이 아니라 안내인 줄('급식 없음'·'휴무'·'미운영').

    괄호 밖 본문에서 `매주 ○요일`이 들어 있는 문장의 서술만 본다.
    (괄호 안 부연의 '없음'은 일정을 지우지 않는다.)
    """
    bare = _without_paren_notes(line)
    if not REC_NEGATIVE_RE.search(bare):
        return False
    rec = find_recurrence(bare)
    if not rec:
        return True
    clause = bare
    for m in CLAUSE_RE.finditer(bare):
        if m.start() <= rec["match"][0] < m.end():
            clause = m.group(0)
            break
    return bool(REC_NEGATIVE_RE.search(clause))


def find_recurrence_period(line: str, line_no: int, base: dt.date) -> tuple[dict, dict] | None:
    """같은 줄에 `(12/29~1/22)`처럼 기간이 함께 적힌 반복 일정의 시작·종료 날짜 토큰.

    기간은 '~'·'부터 … 까지' 같은 이음말로 이어진 두 날짜만 인정하고,
    한 줄에 날짜가 하나뿐이면 기간이 없는 것으로 본다.
    """
    toks = D.find_tokens(line, line_no, base)
    for a, b in zip(toks, toks[1:]):
        gap = line[a["end"]:b["start"]]
        if len(gap) <= 30 and RANGE_GAP.search(gap) and not SENTENCE_PUNCT.search(gap):
            if b["date"] >= a["date"]:
                return a, b
    return None


def find_recurrence_until_only(line: str, line_no: int, base: dt.date) -> dict | None:
    """'… 2027년 1월 22일까지'처럼 종료일 하나만 적힌 반복의 종료일 토큰.

    시작일이 따로 없으므로 기준일(base) 이후 첫 해당 요일부터 반복하고,
    적힌 날짜를 UNTIL로 쓴다. 날짜가 하나뿐이고 바로 뒤에 '까지'가 올 때만 인정한다.
    """
    toks = D.find_tokens(line, line_no, base)
    if len(toks) != 1:
        return None
    tok = toks[0]
    if UNTIL_TAIL_RE.match(line[tok["end"]:tok["end"] + 8]):
        return tok
    return None


# 한국시각 23:59:59 = UTC 14:59:59. 시간 지정 일정의 UNTIL은 RFC 5545에 따라 UTC(Z)로 적는다.
# 23:59:59Z로 적으면 한국시각 다음 날 08:59:59가 되어, 종료일 다음 날 아침 일정이 하루 더 생긴다(v1.8).
UNTIL_KST_END_UTC = "T145959Z"


def rrule_until(rrule: str, until_date: str, all_day: bool = False) -> str:
    """반복 규칙에 종료일(UNTIL)을 붙인다(RFC 5545 형식).

    - 종일 반복: DTSTART가 DATE이므로 UNTIL도 DATE — `…;UNTIL=20270122`.
    - 시간 지정 반복: DTSTART가 TZID 현지 시각이므로 UNTIL은 UTC — `…;UNTIL=20270122T145959Z`
      (한국시각 1/22 23:59:59).
    """
    day = until_date.replace("-", "")
    return rrule + ";UNTIL=" + (day if all_day else day + UNTIL_KST_END_UTC)


# 일정 이름 후보에서 걷어 낼 시각·주기·기간 표기.
REC_TIME_WORD_RE = re.compile(
    r"(?:오전|오후)\s*\d{1,2}\s*시(?:\s*\d{1,2}\s*분)?"
    r"|\d{1,2}\s*시(?:\s*\d{1,2}\s*분)?"
    r"|\d{1,2}\s*:\s*\d{2}(?:\s*[~∼\-–—]\s*\d{1,2}\s*:\s*\d{2})?"
    r"|오전|오후"
)
REC_FILLER_RE = re.compile(r"매주|격주|매월|매달|부터|까지")
REC_MARK_RE = re.compile(r"[()\[\]{}<>·:;,~∼\-–—/\\|]")


def _recur_label(segment: str) -> str:
    """반복 표기 주변 글자에서 일정 이름만 남긴다(시각·주기·기간·구두점 제거).

    '방과후 수업 ' → '방과후 수업', ' 오전 8시 (' → '' (시각만 있어 이름이 없음).
    """
    if not segment:
        return ""
    s = _without_paren_notes(segment)
    # 한 줄에 문장이 이어지면 마지막 문장만 이름 후보로 본다(v1.9).
    # ('참가신청은 12월 10일까지. 방과후 수업 매주 화·목 …' → '방과후 수업')
    parts = SENT_BOUNDARY.split(s)
    if len(parts) > 1:
        s = parts[-1]
    s = REC_TIME_WORD_RE.sub(" ", s)
    s = REC_FILLER_RE.sub(" ", s)
    s = DATE_RE.sub(" ", s)
    s = REC_MARK_RE.sub(" ", s)
    s = re.sub(r"\s{2,}", " ", s)
    return util.clean_label(s, 40)


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """지정한 구간(반복 표기·날짜 토큰)을 공백으로 가린 같은 길이의 문자열."""
    chars = list(text)
    for start, end in spans:
        for k in range(max(0, start), min(end, len(chars))):
            chars[k] = " "
    return "".join(chars)


def recurrence_label(segment: str) -> str:
    """반복 표기 뒤 문장에서 일정 이름만 남긴다.

    '방과후 수업 14:00 (' → '방과후 수업' — 시간·기간 괄호가 제목에 깨져 남지 않게 한다.
    """
    s = re.sub(r"\d{1,2}\s*:\s*\d{2}(?:\s*[~∼\-–—]\s*\d{1,2}\s*:\s*\d{2})?", " ", segment)
    s = re.sub(r"[(\[（].*?[)\]）]", " ", s)
    s = re.sub(r"[()（）\[\]{}]", " ", s)
    s = s.replace("~", " ").replace("∼", " ")
    return util.clean_label(s, 40)


def _strip_recurrence_phrase(text: str) -> str:
    """일정 이름에 섞인 반복 표기를 걷어 낸다(날짜가 하나뿐인 줄의 이름 정리).

    '매주 화요일 12월 10일 학부모 상담'처럼 반복 표기와 날짜가 함께 있는 줄에서
    일정 이름이 '매주 화요일'만 남지 않게 한다.
    """
    if not text:
        return text
    rec = find_recurrence(text)
    if not rec:
        return text
    return recurrence_label(text[:rec["match"][0]] + " " + text[rec["match"][1]:])


def recurrence_last(rec: dict, first: dt.date, until: dt.date | None) -> dt.date | None:
    """반복 규칙의 마지막 실제 발생일(종료일까지 범위 안에서).

    '12/29~1/22 매주 화·목'이면 기간 끝은 1/22(금)이지만 마지막 수업은 1/21(목)이다.
    종료일을 그대로 마지막 회차로 말하면 요일을 착각하므로, 규칙을 그대로 따라 계산한다(v1.9).
    """
    if until is None or until < first:
        return None
    if rec["freq"] == "MONTHLY":
        y, m = until.year, until.month
        for _ in range(24):
            try:
                cand = dt.date(y, m, rec["by_month_day"])
            except (ValueError, TypeError):
                cand = None
            if cand is not None and first <= cand <= until:
                return cand
            m, y = (12, y - 1) if m == 1 else (m - 1, y)
        return None
    wanted = {WD_INDEX[d] for d in rec["days"]}
    interval = max(1, int(rec.get("interval") or 1))
    week_anchor = first - dt.timedelta(days=first.weekday())  # 첫 발생일이 든 주의 월요일
    day = until
    for _ in range(60):
        if day < first:
            return None
        week = (day - week_anchor).days // 7
        if day.weekday() in wanted and week % interval == 0:
            return day
        day -= dt.timedelta(days=1)
    return None


def first_occurrence(rec: dict, base: dt.date) -> dt.date:
    """반복 규칙의 기준일 이후 첫 발생일(기준일 포함)."""
    if rec["freq"] == "MONTHLY":
        y, m = base.year, base.month
        for _ in range(24):
            try:
                cand = dt.date(y, m, rec["by_month_day"])
            except ValueError:
                cand = None
            if cand is not None and cand >= base:
                return cand
            m, y = (1, y + 1) if m == 12 else (m + 1, y)
        return base
    wanted = [WD_INDEX[d] for d in rec["days"]]
    for add in range(8):
        cand = base + dt.timedelta(days=add)
        if cand.weekday() in wanted:
            return cand
    return base


SHORT_UNIT_RE = re.compile(
    r"(?<![가-힣A-Za-z0-9])([가-힣A-Za-z0-9○·]{2,10}(?:초|중|고))"
    r"(?=\s|$|[,.)\]]|에서는|에서|담임|교사)"
)
SHORT_UNIT_BLOCK = {
    "공고", "광고", "보고", "비고", "참고", "최고", "예고", "신고", "중고", "안내",
}
SHORT_UNIT_BLOCK_SUFFIX = ("공고", "광고", "보고", "신고", "참고", "비고")


def _kind_of(label: str) -> str:
    for kind, kws in KIND_RULES:
        for kw in kws:
            if kw in label:
                return kind
    return "other"


def _kind_from_tail(tail: str) -> tuple[str, str] | None:
    """날짜 뒤 문장에서 마감·신청·제출 같은 행동을 읽는다('12월 10일까지 신청').

    '봉사활동은 12월 10일까지 신청하세요'처럼 무엇을 하는지(행동)가 날짜 뒤에 오면
    일정 이름만으로는 종류를 알 수 없다. 이때 뒤 문장의 행동을 종류로 본다(v1.9).
    반환: (종류, 이름에 붙일 행동 말)
    """
    for kind, kws in KIND_RULES:
        for kw in kws:
            if kw in tail:
                return kind, kw
    return None


def _cat_of_text(text: str) -> str | None:
    for kw in PREP_KW:
        if kw in text:
            return "준비물"
    for kw in DOC_KW:
        if kw in text:
            return "서류"
    for kw in DRESS_KW:
        if kw in text:
            return "복장"
    for kw in PAY_KW:
        if kw in text:
            return "납부"
    return None


def _is_heading(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if s.startswith(HEAD_BOX):
        return True
    if re.match(r"^\d{1,2}\.\s*\S", s) and not DATE_RE.search(s):
        return True
    if s.endswith(":") and len(s) <= 30:
        return True
    return False


def classify_doc_type(text: str) -> str:
    """문서 유형 이름 하나를 돌려준다(가장 많이 맞는 유형)."""
    scores = {
        "학부모 안내문": {
            # 유치원·어린이집·초등학교 공통
            "가정통신문": 4, "학부모": 3, "유치원": 3, "원아": 3, "학급": 2,
            "담임": 2, "현장학습": 3, "어린이집": 3, "초등학교": 3, "안내문": 2,
            # 어린이집 알림장(키즈노트 등)
            "알림장": 4, "키즈노트": 4, "등원": 2, "하원": 2, "낮잠": 2,
            "보육료": 2, "보육교사": 2, "반 원아": 2,
            # 초등학교 가정통신문(e알리미·하이클래스 등)
            "e알리미": 4, "알리미": 2, "하이클래스": 4, "학교": 1, "학생": 2,
            "자녀": 2, "등교": 2, "하교": 2, "방과후": 2, "돌봄": 2, "돌봄교실": 3,
            "스쿨뱅킹": 3, "수련회": 3, "수학여행": 3, "소풍": 3, "학부모총회": 3,
            "수강신청": 2, "우유급식": 2, "급식": 1, "교외체험학습": 3,
            "현장체험학습": 3, "체험학습": 2, "담임교사": 2, "교무실": 2, "회신서": 2,
        },
        "공모전 요강": {
            "공모": 4, "요강": 4, "응모": 3, "출품": 3, "심사": 2, "시상": 3,
            "작품": 2, "주최": 2, "접수": 1,
        },
        "지원사업 공고": {
            "지원사업": 5, "보조금": 4, "신청 자격": 4, "선정": 3, "자부담": 3,
            "사업": 2, "공고": 2, "지원 금액": 3, "가구": 2,
        },
        "공동주택 관리공고": {
            "입주민": 5, "관리사무소": 5, "아파트": 3, "동 대표": 3, "승강기": 2,
            "소방": 1, "주차": 1,
        },
    }
    best, best_score = "일반 안내문", 0
    for name in ("학부모 안내문", "공모전 요강", "지원사업 공고", "공동주택 관리공고"):
        score = sum(w for kw, w in scores[name].items() if kw in text)
        if score > best_score:
            best, best_score = name, score
    return best


DOC_TYPE_CODE = {
    "학부모 안내문": "school_notice",
    "공모전 요강": "contest",
    "지원사업 공고": "grant",
    "공동주택 관리공고": "apartment",
    "일반 안내문": "general",
}


def pick_title(lines: list[str]) -> str:
    best, best_score = "", -1
    for raw in lines[:8]:
        s = raw.strip()
        if not s or util.EMAIL_RE.search(s):
            continue
        cand = util.strip_marker(s)
        cand = re.sub(r"^\[[^\]]{0,24}\]\s*", "", cand).strip()
        if len(cand) < 5:
            continue
        score = 0
        if re.search(r"안내|공고|요강|모집|알림|통신문", cand):
            score += 3
        if 8 <= len(cand) <= 60:
            score += 2
        if cand.endswith("안내") or cand.endswith("공고") or cand.endswith("요강"):
            score += 1
        if score > best_score:
            best, best_score = cand, score
    return best or "제목 미확인 안내문"


def pick_issuer(lines: list[str]) -> str:
    for raw in lines:
        m = re.search(
            r"(?:주최|주관|발신|보낸곳|작성)\s*[:：]\s*([^\n]{2,40}?)"
            r"(?=\s{2,}|\s*(?:주최|주관|문의|전화|팩스|$))",
            raw,
        )
        if m:
            cand = m.group(1).strip(" ,·/")
            if len(cand) >= 2:
                return cand
    for raw in lines[:4]:
        if "공고" in raw or "시에서는" in raw:
            m = re.search(r"([○가-힣]{1,6}시)(?=\s|에서는|가\s|는\s)", raw)
            if m:
                return m.group(1)
    for raw in lines[:4]:
        m = re.search(
            r"([○가-힣A-Za-z0-9·]{2,12}(?:시청|구청|군청|유치원|어린이집|초등학교|중학교|고등학교|"
            r"재단|공단|문화원|센터|관리사무소|협회|진흥원))",
            raw,
        )
        if m:
            return m.group(1)
    # 줄임 표기(○○초·○○중·○○고)는 앞뒤 경계가 분명할 때만 기관명으로 본다.
    for raw in lines[:4]:
        for m in SHORT_UNIT_RE.finditer(raw):
            cand = m.group(1)
            if cand in SHORT_UNIT_BLOCK or cand.endswith(SHORT_UNIT_BLOCK_SUFFIX):
                continue
            return cand
    return ""


def find_sections(lines: list[str]) -> list[dict]:
    out = []
    for i, raw in enumerate(lines):
        s = raw.strip()
        if not s or DATE_RE.search(s):
            continue
        if s.startswith(HEAD_BOX) or (re.match(r"^\d{1,2}\.\s*\S", s) and len(s) <= 30):
            text = util.clean_label(s, 40)
            if text and len(text) >= 2:
                out.append({"line": i + 1, "heading": text})
    return out


def _label_from(title: str) -> str:
    t = re.sub(r"\[[^\]]*\]", " ", title)
    t = re.sub(r"(안내문|안내|공고문|공고|요강|모집)$", "", t.strip())
    return util.clean_label(t, 36) or "본 행사"


def _context_from_line(raw: str) -> str:
    """소제목·제목 줄에서 마감 이름에 붙일 문맥만 남긴다(없으면 빈 문자열).

    날짜·번호·콜론이 있는 줄(항목 줄)과 설명 문장은 소제목으로 보지 않는다.
    '제목 미확인 안내문'처럼 제목을 찾지 못한 값도 문맥으로 쓰지 않는다.
    """
    raw_s = (raw or "").strip()
    # '※ 우천 시 연기'처럼 참고 표시로 시작하는 줄은 덧붙인 안내라 문맥이 아니다(v1.12).
    if raw_s.startswith(CONTEXT_NOTE_START):
        return ""
    if ORG_PLACEHOLDER_RE.match(raw_s):
        # '○○초등학교 학부모 상담'은 글머리표 목록이 아니다 — '○○'를 떼지 않고 기관 이름째 걷어 낸다(v1.12).
        s = raw_s
    elif raw_s.startswith(BULLET_START):
        # 글머리표로 시작하는 줄('- 실내화'·'• 물통'·'· 준비물')은 목록 항목이다.
        # 항목 이름은 무엇에 대한 마감인지 알려 주지 않으므로 문맥 후보에서 뺀다(v1.11).
        return ""
    else:
        s = util.strip_marker(raw_s)
    # '실내화, 물통, 세면도구'처럼 쉼표로 나열한 줄은 목록이라 문맥으로 쓰지 않는다(v1.12).
    if CONTEXT_LIST_RE.search(s):
        return ""
    # '[학부모 상담 안내]'처럼 괄호 표시만 있는 줄은 괄호 속이 제목이다.
    bracket = re.fullmatch(r"\[([^\]]{2,24})\]", s)
    if bracket:
        s = bracket.group(1).strip()
    if not s or len(s) > 30 or DATE_RE.search(s) or re.search(r"[:：]", s):
        return ""
    if CONTEXT_SECTION_RE.match(s):
        return ""
    if re.search(r"\d", s) or CONTEXT_SENTENCE_RE.search(s):
        return ""
    s = re.sub(r"\[[^\]]{0,24}\]|\([^)]{0,24}\)", " ", s)
    s = CONTEXT_ORG_RE.sub("", s.strip())
    s = CONTEXT_SUFFIX_RE.sub("", s.strip())
    s = util.clean_label(s, 24)
    return s if util.has_korean(s, 2) else ""


INLINE_LABEL_RE = re.compile(r"[,，]?\s*[가-힣 ]{2,8}\s*[:：]")


def _topic_of_sentence(seg: str) -> str:
    """앞문장 하나에서 '무엇에 대한' 대상 이름만 뽑는다(없으면 빈 문자열)(v1.12).

    - '준비물: 실내화, 물통'처럼 라벨 목록 문장은 대상이 아니다.
    - '…14:00 (12/29~1/22), 준비물: 실내화'처럼 뒤에 붙은 라벨 목록은 잘라 낸다.
    - '겨울방학 독서교실을 운영합니다'처럼 서술 문장은 대상 이름('겨울방학 독서교실')만 남긴다.
      대상이 분명하지 않은 설명 문장('희망자에 한해 진행합니다')은 쓰지 않는다.
    """
    s = (seg or "").strip()
    m = INLINE_LABEL_RE.search(s)
    if m:
        s = s[:m.start()]
    s = s.strip(" ,.。;")
    if not s:
        return ""
    if CONTEXT_SENTENCE_RE.search(s):
        topic = SENTENCE_TOPIC_RE.match(s)
        if not topic:
            return ""
        s = topic.group("np")
    s = _without_paren_notes(s)
    s = REC_TIME_WORD_RE.sub(" ", s)
    # '학부모 상담 12/3 15:00'처럼 날짜가 든 앞문장은 날짜를 걷어 내고 대상 이름만 남긴다(v1.12 보완).
    s = D.DATE_RE.sub(" ", s)
    s = REC_FILLER_RE.sub(" ", s)
    s = util.clean_label(s, 24)
    if not s or CONTEXT_LIST_RE.search(s) or CONTEXT_SECTION_RE.match(s):
        return ""
    s = CONTEXT_ORG_RE.sub("", s).strip()
    if not util.has_korean(s, 2) or GENERIC_DEADLINE_RE.match(s):
        return ""
    return s


def _split_prior_sentences(text: str) -> list[str]:
    """날짜 앞 글자를 문장 단위로 나눈다. 숫자 뒤 마침표(날짜 표기)에서는 끊지 않고, 시각 뒤 마침표('15:00.')는 끊는다(v1.12)."""
    parts: list[str] = []
    start = 0
    for m in PRE_SENT_END_RE.finditer(text):
        parts.append(text[start:m.start()])
        start = m.end()
    parts.append(text[start:])
    return parts


def _prior_sentence_context(masked: str, bounds: list[tuple[int, int]], idx: int) -> str:
    """같은 줄에서 이 문장 바로 앞 문장의 일정 이름을 문맥으로 잡는다(v1.11).

    '학부모 상담 격주 목요일 15:00 (12/3~1/28). 신청 마감: 12/2 17:00' 한 줄에서
    뒷문장의 '신청 마감'에 앞문장의 '학부모 상담'을 붙이기 위한 값이다.
    날짜·반복 표기는 이미 가려 둔 문자열(masked)을 쓰고, 시각·괄호 부연은 걷어 낸다.
    """
    for k in range(idx - 1, -1, -1):
        start, end = bounds[k]
        # v1.12: '준비물: 앞치마'처럼 라벨 목록 문장은 건너뛰고 대상이 적힌 문장까지 거슬러 올라간다.
        seg = _topic_of_sentence(masked[start:end])
        if seg:
            return seg
    return ""


def _context_name(lines: list[str], idx: int, title: str) -> str:
    """'신청 마감'처럼 대상이 빠진 이름에 붙일 문맥 — 가까운 소제목, 없으면 문서 제목."""
    for j in range(idx - 1, -1, -1):
        cand = _context_from_line(lines[j])
        if cand:
            return cand
    return _context_from_line(title)


def _deadline_label(context: str, generic: str) -> str:
    """문맥 + '신청 마감'을 겹치지 않게 잇는다('학부모 상담' + '신청 마감' → '학부모 상담 신청 마감')."""
    m = GENERIC_DEADLINE_RE.match(generic)
    action = (m.group(1) or "").strip() if m else ""
    if not action:
        return f"{context} 마감"
    if action in context:
        # 소제목에 이미 '신청'이 있으면('방과후학교 수강 신청') 행동을 한 번만 쓴다.
        return f"{context} 마감"
    return f"{context} {action} 마감"


def _with_context(left: str, lines: list[str], idx: int, title: str = "") -> str:
    """마감만 적힌 이름이면 문맥을 붙여 무엇을 신청·제출하는지 남긴다(문맥이 없으면 그대로)."""
    if not GENERIC_DEADLINE_RE.match(left):
        return left
    context = _context_name(lines, idx, title) if lines else _context_from_line(title)
    if not context or context.endswith("마감"):
        return left
    return util.clean_label(_deadline_label(context, left), 36)


def _label_after_date(line: str, start: int) -> str:
    """날짜가 줄 앞에 올 때, 그 줄의 나머지 텍스트에서 일정명을 잡는다.

    '12월 11일 금요일 우유급식비 납부' → '우유급식비 납부'
    '2026. 12. 7.(월) ~ 2026. 12. 18.(금) 18:00 (평일 09:00~18:00)' → ''(제목으로 쓰기 어려움)
    """
    right = re.split(r"[;。]|,\s", line[start:])[0]  # 쉼표는 금액(5,000원)을 자르므로 공백 뒤 쉼표만 끊는다
    for _ in range(3):
        before = right
        right = LEAD_PARTICLE_RE.sub("", right)
        right = WEEKDAY_WORD_RE.sub("", right)
        right = LEAD_TIME_RE.sub("", right)
        if right == before:
            break
    cand = util.clean_label(right, 40)
    if len(cand) < 2 or not util.has_korean(cand, 2):
        return ""
    if re.match(r"^[\d(\[{]", cand):
        return ""
    return cand


def _is_reserve(line: str) -> bool:
    return any(k in line for k in RESERVE_KW)


def _keep_relative(tok: dict, line: str) -> bool:
    """상대 날짜가 '일정'으로 성립하는지. '오늘의 날씨' 같은 문장은 일정이 아니다.

    '이번 주 금요일'처럼 요일을 콕 집은 표기는 그 자체로 일정이고,
    '오늘·내일' 같은 단어만 있을 때는 마감·행동·시각이 같은 줄에 있어야 한다.
    """
    if tok.get("stated_weekday"):
        return True
    after = line[tok["end"]:tok["end"] + 6]
    if re.match(r"^\s*까지", after):
        return True
    if REL_ACTION_RE.search(line):
        return True
    return bool(D.times_in(line))


def build_events(lines: list[str], base: dt.date, title: str) -> tuple[list[dict], list[str]]:
    warnings: list[str] = []
    events: list[dict] = []
    prev_heading = ""
    heading_by_line: dict[int, str] = {}
    for i, raw in enumerate(lines):
        s = raw.strip()
        if s and not DATE_RE.search(s) and len(util.strip_marker(s)) <= 30:
            prev_heading = util.strip_marker(s)
        heading_by_line[i] = prev_heading

    # 반복 표기가 있는 줄을 먼저 가려 둔다.
    # - 기간(12/29~1/22)이 함께 있으면 그 기간이 끝나는 날까지 반복하는 한 건으로 만든다.
    # - 날짜가 하나만 적힌 줄은 그 날짜를 그대로 쓰고 반복은 붙이지 않는다(v1.6 동작).
    # - '급식 없음'·'휴무'·'미운영'처럼 안내만 적은 줄은 일정으로 만들지 않는다.
    rec_plans: dict[int, dict] = {}
    for i, raw in enumerate(lines):
        rec = find_recurrence(raw)
        if not rec:
            continue
        if is_negative_notice(raw):
            rec_plans[i] = {"skip": True}
            continue
        period = find_recurrence_period(raw, i + 1, base)
        if period:
            rec_plans[i] = {"rec": rec, "period": period}
            continue
        until_tok = find_recurrence_until_only(raw, i + 1, base)
        if until_tok:
            # '~까지'만 적힌 반복: 기준일 이후 첫 해당 요일부터 적힌 날짜(UNTIL)까지.
            rec_plans[i] = {"rec": rec, "until_only": until_tok}
        elif D.find_tokens(raw, i + 1, base):
            # 날짜가 하나만 적힌 줄은 그 날짜를 그대로 쓰고 반복은 붙이지 않는다(날짜 일정으로 처리).
            rec_plans[i] = {"skip_recur": True}
        else:
            rec_plans[i] = {"rec": rec, "period": None}
    period_lines = {
        i for i, plan in rec_plans.items() if plan.get("period") or plan.get("until_only")
    }
    skip_lines = {i for i, plan in rec_plans.items() if plan.get("skip")}

    per_line: list[tuple[int, str, list[dict]]] = []
    last_event_date: dt.date | None = None
    for i, raw in enumerate(lines):
        if i in period_lines or i in skip_lines:
            continue
        abs_toks = D.find_tokens(raw, i + 1, base)
        # '당일'은 같은 줄의 날짜, 없으면 직전 일정의 날짜를 가리킨다(추측하지 않는다).
        same_day = None if abs_toks else last_event_date
        rel_toks = D.find_relative_tokens(raw, i + 1, base, same_day=same_day)
        is_caution = bool(CAUTION_LINE_RE.search(raw))
        if is_caution:
            # 주의 문장의 '당일 오전 10시까지'는 조건 설명이므로 일정으로 만들지 않는다.
            rel_toks = []
        else:
            rel_toks = [t for t in rel_toks if _keep_relative(t, raw)]
        toks = sorted(abs_toks + rel_toks, key=lambda t: t["start"])
        if toks:
            per_line.append((i, raw, toks))
            if not is_caution:
                last_event_date = dt.date.fromisoformat(toks[-1]["date"])

    for line_idx, line, toks in per_line:
        j = 0
        while j < len(toks):
            a = toks[j]
            b = None
            gap_text = ""
            if j + 1 < len(toks):
                gap_text = line[a["end"]:toks[j + 1]["start"]]
                if (
                    len(gap_text) <= 30
                    and RANGE_GAP.search(gap_text)
                    and not SENTENCE_PUNCT.search(gap_text)
                ):
                    b = toks[j + 1]

            window_end = b["start"] if b else len(line)
            seg = line[a["end"]:window_end]
            if not b:
                # 시간은 같은 문장 안에서만 본다. '12/3 15:00. 신청 마감: 12/2 17:00'처럼 마침표 뒤에
                # 다른 일정의 시각이 있으면 앞 일정의 종료 시각(15:00~17:00)으로 새지 않게 자른다(v1.12 보완).
                sent_end = PRE_SENT_END_RE.search(line, a["end"])
                if sent_end:
                    seg = line[a["end"]:sent_end.start() + 1]
            ts = D.times_in(seg)
            start_t = ts[0] if ts else None
            end_t = ts[1] if (not b and len(ts) >= 2) else None
            if b:
                seg2 = line[b["end"]:]
                ts2 = D.times_in(seg2)
                end_t = ts2[0] if ts2 else None

            before = line[:a["start"]]
            prior: list[str] = []
            sentences = _split_prior_sentences(before)
            if len(sentences) > 1:
                # v1.12: 같은 줄에 앞문장이 있으면('…운영합니다. 신청 마감: 12/10') 날짜 바로 앞 문장만
                # 이름으로 쓰고, 앞문장들은 '신청 마감'의 대상(문맥)을 찾는 데만 쓴다.
                prior = sentences[:-1]
                before = sentences[-1]
            left = util.clean_label(before)
            left = _strip_recurrence_phrase(left)
            if prior and left and GENERIC_DEADLINE_RE.match(left):
                for sent in reversed(prior):
                    ctx = _topic_of_sentence(sent)
                    if ctx:
                        left = util.clean_label(_deadline_label(ctx, left), 36)
                        break
            gap_words = util.clean_label(gap_text.replace("부터", " "), 30)
            if (not left or len(left) <= 4) and util.has_korean(gap_words, 2):
                left = gap_words
            if not left:
                # 날짜가 줄 앞에 오는 줄('12월 11일 금요일 우유급식비 납부')은
                # 윗줄 제목을 가져오지 않고 그 줄의 나머지에서 일정명을 잡는다.
                left = _strip_recurrence_phrase(_label_after_date(line, (b["end"] if b else a["end"])))
            if not left:
                heading_cand = util.clean_label(heading_by_line.get(line_idx, ""), 30)
                if heading_cand and len(heading_cand) >= 2:
                    left = heading_cand
            if not left:
                left = "일정"

            if len(left) >= 6:
                left = re.sub(r"([가-힣])(?:이|가|은|는|을|를)$", r"\1", left)
            # '신청 마감: 12/2 17:00'처럼 라벨만 적힌 줄은 윗줄 제목·문서 제목으로 대상을 밝힌다(v1.10).
            left = _with_context(left, lines, line_idx, title)

            kind = _kind_of(left)
            if kind == "other":
                # '봉사활동은 12월 10일까지 신청'처럼 행동이 날짜 뒤에 오면 그 행동으로 종류를 정한다.
                tail_kind = _kind_from_tail(seg)
                if tail_kind:
                    kind, action = tail_kind
                    bare = PARTICLE_TAIL_RE.sub("", left) if len(left) >= 4 else left
                    left = util.clean_label(f"{bare} {action}", 40)
            if left in ALIAS_LABELS:
                left = _label_from(title)
                kind = "event"
            reserve = _is_reserve(line)
            if reserve:
                kind = "reserve"

            start_date = a["date"]
            end_date = b["date"] if b else a["date"]
            events.append(
                {
                    "label": left,
                    "kind": kind,
                    "kind_label": KIND_LABEL.get(kind, "일정"),
                    "start": start_date,
                    "end": end_date,
                    "start_time": D.hhmm(start_t),
                    "end_time": D.hhmm(end_t),
                    "all_day": start_t is None,
                    "weekday": D.weekday_of(dt.date.fromisoformat(start_date)),
                    "stated_weekday": a["stated_weekday"],
                    "reserve": reserve,
                    "is_deadline": kind in ("application", "change", "submission", "payment")
                    or "마감" in left,
                    "source": {"line": a["line"], "quote": util.quote(line)},
                    "assumptions": _assumptions(a, reserve),
                }
            )
            j += 2 if b else 1

    # 반복 일정: '매주 화·목'·'매월 15일'처럼 주기만 적힌 줄, 기간(12/29~1/22)이 함께 적힌 줄,
    # 종료일만 적힌 줄('2027년 1월 22일까지'). 일정 이름은 반복 표기 앞 글자도 후보로 본다(v1.8).
    for i, plan in sorted(rec_plans.items()):
        if plan.get("skip") or plan.get("skip_recur"):
            continue
        raw = lines[i]
        rec = plan["rec"]
        period = plan.get("period")
        until_tok = plan.get("until_only")
        m_start, m_end = rec["match"]
        line_toks = D.find_tokens(raw, i + 1, base)
        masked = _mask_spans(
            raw, [(m_start, m_end)] + [(t["start"], t["end"]) for t in line_toks]
        )
        if period:
            # 기간이 있는 반복: 기간 시작일 이후 첫 해당 요일부터, 기간 마지막 날까지(UNTIL).
            start_tok, end_tok = period
            occur = first_occurrence(rec, dt.date.fromisoformat(start_tok["date"]))
            until_date = end_tok["date"]
            mid_end = start_tok["start"] if start_tok["start"] >= m_end else m_end
            tail_from = end_tok["end"]
        elif until_tok:
            # 종료일만 적힌 반복: 기준일 이후 첫 해당 요일부터 적힌 날짜까지.
            occur = first_occurrence(rec, base)
            until_date = until_tok["date"]
            mid_end = until_tok["start"] if until_tok["start"] >= m_end else m_end
            tail_from = until_tok["end"]
        else:
            occur = first_occurrence(rec, base)
            until_date = None
            mid_end = len(raw)
            tail_from = len(raw)

        # 시간은 반복 표기 뒤 조각 → 기간 꼬리 → 줄 전체 순서로 본다(결정적).
        ts: list[dict] = []
        for segment in (raw[m_end:mid_end], raw[tail_from:], raw):
            ts = D.times_in(segment)
            if ts:
                break
        start_t = ts[0] if ts else None
        end_t = ts[1] if len(ts) >= 2 else None

        # 기간이 적힌 줄은 그 기간 밖에 문장이 더 이어질 수 있다(예: '… 필기도구. 참가신청은 12월 10일까지.').
        # 마침표로 끊긴 다른 문장의 날짜는 반복·기간과 섞지 않고 따로 일정으로 만든다(v1.9).
        if period:
            events.extend(
                _sentence_events(
                    raw,
                    i + 1,
                    base,
                    rec["match"],
                    [(t["start"], t["end"]) for t in period],
                    heading_by_line.get(i, ""),
                )
            )

        # 일정 이름 후보: 반복 표기 앞 글자 → 표기 뒤(기간·종료일 앞) 글자 → 기간·종료일 뒤 글자.
        label = ""
        for segment in (masked[:m_start], masked[m_end:mid_end], masked[tail_from:]):
            cand = _recur_label(segment)
            if len(cand) >= 2 and util.has_korean(cand, 2):
                label = cand
                break
        recurrence = {k: rec[k] for k in ("freq", "interval", "days", "by_month_day", "text")}
        if until_date:
            recurrence["until"] = until_date
            rrule = rrule_until(rec["rrule"], until_date, all_day=start_t is None)
            last_day = recurrence_last(rec, occur, dt.date.fromisoformat(until_date))
            if last_day is not None:
                recurrence["last"] = last_day.isoformat()
                recurrence["last_weekday"] = D.weekday_of(last_day)
        else:
            rrule = rec["rrule"]
        if not util.has_korean(label, 2):
            heading_cand = util.clean_label(heading_by_line.get(i, ""), 30)
            label = heading_cand if len(heading_cand) >= 2 else "반복 일정"
        start_date = occur.isoformat()
        kind = _kind_of(label)
        events.append(
            {
                "label": label,
                "kind": kind,
                "kind_label": KIND_LABEL.get(kind, "일정"),
                "start": start_date,
                "end": start_date,
                "start_time": D.hhmm(start_t),
                "end_time": D.hhmm(end_t),
                "all_day": start_t is None,
                "weekday": D.weekday_of(dt.date.fromisoformat(start_date)),
                "stated_weekday": None,
                "reserve": False,
                "is_deadline": kind in ("application", "change", "submission", "payment"),
                "recurrence": recurrence,
                "rrule": rrule,
                "source": {"line": i + 1, "quote": util.quote(raw)},
                "assumptions": [],
            }
        )
        if until_date is None:
            warnings.append(
                f"'{label}' 반복 일정은 끝나는 날이 없어 계속 반복됩니다 — 반복 종료일을 확인해 주세요"
            )
            if rec["interval"] == 2:
                warnings.append(
                    f"'{label}' 격주 첫 회 날짜는 기준일 기준으로 잡았으니 첫 주 여부를 확인하세요"
                )
        elif until_date < start_date:
            warnings.append(
                f"'{label}' 반복 종료일({until_date})이 첫 발생일({start_date})보다 앞서 "
                "반복이 만들어지지 않습니다 — 원문 날짜를 확인해 주세요"
            )
        # 기간 끝과 실제 마지막 회차가 다르면(예: 1/22 금요일까지, 마지막 수업 1/21 목) 함께 알린다.
        last_occ = recurrence.get("last")
        if last_occ and last_occ != until_date:
            warnings.append(
                f"'{label}' 실제 마지막 회차는 {last_occ}({recurrence['last_weekday']})이고 "
                f"기간 표기 끝({until_date}, {D.weekday_of(dt.date.fromisoformat(until_date))})과 다릅니다"
            )

    # 중복 제거(같은 라벨·같은 시작) 후 고정 정렬
    seen = set()
    unique = []
    for ev in events:
        key = (ev["label"], ev["start"], ev["start_time"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(ev)
    unique.sort(
        key=lambda e: (
            e["start"],
            e["start_time"] or "99:99",
            KIND_ORDER.get(e["kind"], 99),
            e["label"],
        )
    )
    for n, ev in enumerate(unique, start=1):
        ev["id"] = f"E{n:02d}"

    for ev in unique:
        if ev["stated_weekday"] and ev["stated_weekday"] != ev["weekday"]:
            warnings.append(
                f"{ev['start']}은 {ev['weekday']}요일인데 문서에는 "
                f"({ev['stated_weekday']})로 적혀 있습니다 — 원문 확인 필요"
            )
    # 연도 추정 건수는 '연도 표기가 없어' 때문에 생긴 가정만 센다.
    # (v1.3부터 assumptions에 상대 날짜·우천 순연 가정도 함께 들어간다.)
    inferred = sum(
        1 for ev in unique
        if any("연도 표기가 없어" in a for a in ev["assumptions"])
    )
    if inferred:
        warnings.append(f"연도 표기가 없는 일정 {inferred}건은 기준일 기준으로 연도를 추정했습니다")
    reserves = sum(1 for ev in unique if ev["reserve"])
    if reserves:
        warnings.append(f"우천 등으로 순연되는 날짜 {reserves}건은 일정이 아니라 '예비일'로 구분했습니다")
    no_time = sum(1 for ev in unique if ev["all_day"] and not ev.get("rrule"))
    if no_time:
        warnings.append(f"시간 표기가 없는 일정 {no_time}건은 종일 일정으로 처리했습니다")
    recurring = sum(1 for ev in unique if ev.get("rrule"))
    if recurring:
        warnings.append(
            f"반복 일정 {recurring}건은 첫 발생일 1건으로 표시하고 캘린더에 반복 규칙(RRULE)을, "
            "기간이 적힌 경우 종료일(UNTIL)까지 넣었습니다"
        )
    past_rel = D.past_relative_note(
        base,
        [
            (ev["label"], ev["start"])
            for ev in unique
            if any(
                a.startswith("상대 날짜") or "당일" in a
                for a in ev["assumptions"]
            )
        ],
    )
    if past_rel:
        warnings.append(past_rel)
    if not unique:
        warnings.append("날짜로 인식된 일정이 없습니다 — 날짜 표기를 확인해 주세요")
    return unique, warnings


def _sentence_label(text: str) -> str:
    """문장형 마감의 일정 이름. '참가신청은'·'신청하세요' → '참가신청'·'신청'."""
    s = POLITE_TAIL_RE.sub("", (text or "").strip())
    s = PARTICLE_TAIL_RE.sub("", s)
    s = s.strip(" .,·")
    if len(s) < 2 or not util.has_korean(s, 2):
        return ""
    return s


def _sentence_events(line: str, line_no: int, base: dt.date, rec_span: tuple[int, int],
                     period_spans: list[tuple[int, int]], heading: str) -> list[dict]:
    """기간이 적힌 반복 줄에서, 마침표로 끊긴 다른 문장의 날짜를 따로 일정으로 만든다.

    '방과후 수업 매주 화·목 14:00 (12/29~1/22), 준비물: 실내화, 필기도구.
     참가신청은 12월 10일까지.' 한 줄에서
    - 기간(12/29~1/22)·반복 표기와 같은 문장의 날짜는 그 반복의 일부로 보고 건너뛴다.
    - 마침표 뒤 문장의 날짜(12/10)는 신청 마감 같은 별개 일정으로 잡는다.
    문서가 한 줄로 붙여 들어와도 마감을 놓치지 않게 하기 위한 규칙이며, 문장 구분이 없으면 잡지 않는다.
    """
    toks = D.find_tokens(line, line_no, base)
    if not toks:
        return []
    masked = _mask_spans(
        line, [rec_span] + list(period_spans) + [(t["start"], t["end"]) for t in toks]
    )
    bounds: list[tuple[int, int]] = []
    start = 0
    for m in SENT_BOUNDARY.finditer(masked):
        bounds.append((start, m.start()))
        start = m.end()
    bounds.append((start, len(masked)))

    def seg_index(pos: int) -> int:
        for k, (s, e) in enumerate(bounds):
            if s <= pos < e:
                return k
        return len(bounds) - 1

    skip = {seg_index(rec_span[0])} | {seg_index(s) for s, _ in period_spans}
    out: list[dict] = []
    for tok in toks:
        k = seg_index(tok["start"])
        if k in skip:
            continue
        seg_start, seg_end = bounds[k]
        left = _sentence_label(util.clean_label(line[seg_start:tok["start"]], 40))
        if not left:
            # '12월 10일까지 신청하세요'처럼 날짜가 문장 앞에 오면 뒤 글자에서 이름을 잡는다.
            left = _sentence_label(_label_after_date(line[:seg_end], tok["end"]))
        if left and GENERIC_DEADLINE_RE.match(left):
            # 같은 줄 앞문장에 일정 이름이 있으면 그 이름을 문맥으로 붙인다(v1.11).
            ctx = _prior_sentence_context(masked, bounds, k)
            if ctx:
                left = util.clean_label(_deadline_label(ctx, left), 36)
        if not left:
            cand = util.clean_label(heading, 30)
            left = cand if len(cand) >= 2 else "일정"
        if heading:
            left = _with_context(left, [heading], 1)
        ts = D.times_in(line[tok["end"]:seg_end])
        start_t = ts[0] if ts else None
        kind = _kind_of(left)
        reserve = _is_reserve(line)
        if reserve:
            kind = "reserve"
        out.append(
            {
                "label": left,
                "kind": kind,
                "kind_label": KIND_LABEL.get(kind, "일정"),
                "start": tok["date"],
                "end": tok["date"],
                "start_time": D.hhmm(start_t),
                "end_time": D.hhmm(ts[1]) if len(ts) >= 2 else None,
                "all_day": start_t is None,
                "weekday": D.weekday_of(dt.date.fromisoformat(tok["date"])),
                "stated_weekday": tok["stated_weekday"],
                "reserve": reserve,
                "is_deadline": kind in ("application", "change", "submission", "payment")
                or "마감" in left,
                "source": {"line": tok["line"], "quote": util.quote(line)},
                "assumptions": _assumptions(tok, reserve),
            }
        )
    return out


def _assumptions(tok: dict, reserve: bool) -> list[str]:
    out: list[str] = []
    if not tok["year_explicit"]:
        out.append("연도 표기가 없어 기준일의 연도로 추정")
    if tok.get("relative"):
        word = tok["relative"]
        if word == "당일":
            out.append("문맥의 행사일(당일)을 기준으로 계산")
        else:
            out.append(f"상대 날짜 '{word}'를 기준일로 계산")
    if reserve:
        out.append("우천 순연 예비일")
    return out


def _split_values(value: str, keep_whole: bool = False) -> list[str]:
    if keep_whole:
        v = value.strip(" .。·")
        return [re.sub(r"\s{2,}", " ", v)[:40]] if v else []
    guarded = re.sub(r"(?<=\d),(?=\d{3})", "\x00", value)
    parts = re.split(r"[,，、/]| 및 ", guarded)
    out = []
    for p in parts:
        p = p.replace("\x00", ",").strip(" .。·")
        p = re.sub(r"\s{2,}", " ", p)
        if len(p) < 1:
            continue
        out.append(p[:40])
    return out


def _item_row(label: str, category: str, line: str, line_no: int, *,
              amount: int | None = None, pay_method: str | None = None) -> dict:
    """항목 한 건. 인라인 목록('준비물: A, B')과 불릿 목록('- A')이 같은 모양을 쓰도록 모은다."""
    row = {
        "label": label,
        "category": category,
        "required": any(k in line for k in ITEM_FLAG_REQUIRED),
        "amount": amount if category == "납부" else None,
        "pay_method": pay_method if category == "납부" else None,
        "source": {"line": line_no, "quote": util.quote(line)},
    }
    return row


def _inline_categories(s: str) -> list[tuple[str, str, str]]:
    """줄에서 항목 종류 라벨('준비물:', '제출서류:' …)별 값을 모두 찾는다.

    - '방과후 수업 매주 화·목 14:00 (12/29~1/22), 준비물: 실내화, 필기도구.'처럼
      시각이 먼저 나와도 종류 키워드가 붙은 콜론을 고른다(v1.9).
    - 한 줄에 여러 종류가 이어져도('… 준비물: 실내화. 제출서류: 동의서 1부.') 각각 따로 잡는다.
    반환: [(종류, 라벨, 값)] — 종류를 찾지 못하면 빈 목록.
    """
    if ":" not in s:
        return []
    marks = list(re.finditer(r"[:：]", s))

    def head_cat(pos: int, floor: int = 0) -> tuple[str | None, str]:
        left = s[floor:pos]
        cut = max(left.rfind(","), left.rfind("."), left.rfind(";"), left.rfind(")"))
        seg = left[cut + 1:] if cut >= 0 else left
        cat = _cat_of_text(util.strip_marker(seg))
        if not cat and cut >= 0 and not seg.strip(" ()[]{}"):
            # '제출서류(필수):'처럼 괄호 뒤에서 라벨이 끊겨 있으면 앞부분까지 본다.
            cat = _cat_of_text(util.strip_marker(left))
        return cat, seg.strip()

    out: list[tuple[str, str, str]] = []
    for k, m in enumerate(marks):
        floor = marks[k - 1].end() if k else 0
        cat, label = head_cat(m.start(), floor)
        if not cat:
            continue
        end = len(s)
        for nxt in marks[k + 1:]:
            if head_cat(nxt.start(), m.end())[0]:
                end = nxt.start()
                break
        out.append((cat, label, s[m.end():end]))
    return out


def _cut_sentence(value: str) -> str:
    """'실내화, 필기도구. 참가신청은 12월 10일까지.' → '실내화, 필기도구.'

    항목 목록 뒤에 다른 문장이 이어지면 그 문장을 항목으로 삼키지 않는다(v1.9).
    숫자 사이의 마침표(1.5)는 문장 끝으로 보지 않는다.
    """
    for m in re.finditer(r"[.;。]", value):
        prev = value[m.start() - 1] if m.start() else ""
        nxt = value[m.start() + 1] if m.start() + 1 < len(value) else ""
        if prev.isdigit() and nxt.isdigit():
            continue
        return value[: m.start()]
    return value


def extract_items(lines: list[str]) -> list[dict]:
    items: list[dict] = []
    section: str | None = None
    joined = "\n".join(lines)
    doc_auto = any(k in joined for k in PAY_AUTO_KW)
    doc_manual = any(k in joined for k in PAY_MANUAL_KW)
    for i, raw in enumerate(lines):
        s = raw.strip()
        if not s:
            continue
        inline = _inline_categories(s)
        if inline:
            for cat_inline, head, raw_value in inline:
                if DATE_RE.search(raw_value[:14]):
                    continue  # 마감·기간을 적은 줄은 항목이 아니라 일정이다
                value = _cut_sentence(raw_value)
                label_prefix = util.clean_label(head, 20)
                for v in _split_values(value, keep_whole=(cat_inline == "납부")):
                    label = label_prefix if cat_inline == "납부" else v
                    items.append(
                        _item_row(
                            label,
                            cat_inline,
                            s,
                            i + 1,
                            amount=_amount_of(v) if cat_inline == "납부" else None,
                            pay_method=_pay_method(s, doc_auto, doc_manual) if cat_inline == "납부" else None,
                        )
                    )
            continue
        if _is_heading(s):
            new_sec = _cat_of_text(util.strip_marker(s))
            section = new_sec  # 항목 키워드가 없는 제목이면 구간 종료
            continue
        if section and s.startswith(BULLET_START) and not DATE_RE.search(s):
            label = util.strip_marker(s)
            if len(label) < 2:
                continue
            items.append(
                _item_row(
                    util.clean_label(label, 40),
                    section,
                    s,
                    i + 1,
                    amount=_amount_of(label) if section == "납부" else None,
                    pay_method=_pay_method(s, doc_auto, doc_manual) if section == "납부" else None,
                )
            )
    # 중복 제거
    seen = set()
    unique = []
    for it in items:
        key = (it["category"], re.sub(r"\s+", "", it["label"]))
        if key in seen:
            continue
        seen.add(key)
        unique.append(it)

    for it in unique:
        if it.get("pay_method") is None:
            it.pop("pay_method", None)
        if it["category"] == "납부":
            amount = it["amount"]
            prefix = util.clean_label(it["source"]["quote"].split(":", 1)[0], 20)
            it["label"] = f"{prefix} {amount:,}원" if amount else (prefix or it["label"])
    return unique


def _pay_method(text: str, doc_auto: bool, doc_manual: bool) -> str | None:
    """납부 항목의 방식. 그 줄에 표기가 없으면 문서 전체에 한 가지 방식만 있을 때만 따른다."""
    if any(k in text for k in PAY_AUTO_KW):
        return "auto"
    if any(k in text for k in PAY_MANUAL_KW):
        return "manual"
    if doc_auto and not doc_manual:
        return "auto"
    if doc_manual and not doc_auto:
        return "manual"
    return None


def _amount_of(text: str) -> int | None:
    m = util.AMOUNT_RE.search(text)
    if not m:
        return None
    return util.parse_amount(m.group(1), m.group(2))


def extract_money(lines: list[str]) -> tuple[list[dict], list[dict]]:
    costs, benefits = [], []
    for i, raw in enumerate(lines):
        for m in util.AMOUNT_RE.finditer(raw):
            amount = util.parse_amount(m.group(1), m.group(2))
            entry = {
                "label": util.clean_label(raw.split(":", 1)[0], 24) if ":" in raw else "",
                "amount": amount,
                "source": {"line": i + 1, "quote": util.quote(raw)},
            }
            if re.search(r"상금|시상|지원\s*금액|지원금|장학|보조", raw):
                benefits.append(entry)
            elif re.search(
                r"참가비|회비|자부담|납부|비용|입금|보육료|급식비|스쿨뱅킹|출금|수익자부담|체험학습비",
                raw,
            ):
                costs.append(entry)
    def _dedupe(rows):
        seen, out = set(), []
        for r in rows:
            key = (r["amount"], r["source"]["line"])
            if key in seen:
                continue
            seen.add(key)
            out.append(r)
        return out

    return _dedupe(costs), _dedupe(benefits)


def extract_by_section(lines: list[str], keywords: tuple[str, ...], max_len: int = 160) -> list[str]:
    """제목(예: □ 유의사항) 아래 불릿 목록을 통째로 잡는다."""
    out: list[str] = []
    active = False
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if _is_heading(s):
            active = any(k in s for k in keywords)
            continue
        if active and s.startswith(BULLET_START):
            body = util.strip_marker(s)
            if len(body) >= 4 and body not in out:
                out.append(body[:max_len])
    return out


def extract_lines_by_keywords(lines: list[str], keywords: tuple[str, ...], max_len: int = 160) -> list[str]:
    out = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        body = util.strip_marker(s)
        if len(body) < 8:
            continue
        if re.search(r"안녕|감사합니다|부탁드립니다|모집합니다|안내합니다|신청하십시오", body):
            continue
        if not any(k in body for k in keywords):
            continue
        if kind_is_heading_only(body, keywords):
            continue
        if "문의" in body:
            continue
        text = body[:max_len].strip()
        if text and text not in out:
            out.append(text)
    return out


def kind_is_heading_only(body: str, keywords: tuple[str, ...]) -> bool:
    stripped = re.sub(r"\s+", "", body)
    for kw in keywords:
        if stripped in (kw + "사항", kw, kw + "안내"):
            return True
    return False


def extract_contacts(lines: list[str]) -> dict:
    phones, emails = [], []
    inquiry = []
    for raw in lines:
        for p in util.PHONE_RE.findall(raw):
            if p not in phones:
                phones.append(p)
        for e in util.EMAIL_RE.findall(raw):
            if e not in emails:
                emails.append(e)
        if "문의" in raw and len(util.strip_marker(raw)) >= 4:
            t = util.clean_label(raw, 80)
            if t not in inquiry:
                inquiry.append(t)
    return {"phones": phones, "emails": emails, "inquiry_lines": inquiry}


def extract_venue(lines: list[str]) -> dict:
    """행사 장소와 집결 장소를 따로 잡는다.

    - '견학 장소: A'와 '집결 장소: B'가 다른 줄에 있으면 둘 다
    - '장소: A (집결: B 09:10)'처럼 한 줄에 있으면 괄호 안을 집결지로 나눈다
    반환: {"event": 행사 장소, "gathering": 집결 장소, "text": 둘 중 하나(대표)}
    """
    event_place = ""
    gathering = ""
    for raw in lines:
        if ":" not in raw and "：" not in raw:
            continue
        line = raw.replace("：", ":")
        head, value = line.split(":", 1)
        head_s = util.strip_marker(head)
        value = value.strip()
        if not value:
            continue
        if any(k in head_s for k in GATHER_HEAD_KW):
            if not gathering:
                gathering = _clean_place(re.split(r"[;。]", value)[0])
            continue
        if not any(k in head_s for k in VENUE_HEAD_KW):
            continue
        # 한 줄 안의 '(집결: ...)' 또는 '집결: ...'을 집결지로 떼어 낸다.
        m = re.search(r"[(\[]\s*(?:집결|집합)[^)\]]*?[:：]\s*([^)\]]+)[)\]]", value)
        if m:
            if not gathering:
                gathering = _clean_place(m.group(1))
            value = value[:m.start()].strip()
        m2 = re.search(r"(?:집결|집합)\s*[:：]\s*([^,;。]+)", value)
        if m2:
            if not gathering:
                gathering = _clean_place(m2.group(1))
            value = value[:m2.start()].strip()
        cand = _clean_place(value)
        if cand and not event_place:
            event_place = cand
    return {
        "event": event_place,
        "gathering": gathering,
        "text": event_place or gathering,
    }


def _clean_place(value: str) -> str:
    """장소 표기 정리 — 감싼 괄호·앞 불릿 기호를 걷어 낸다(시각 표기는 그대로 둔다)."""
    v = util.clean_label(value, 60)
    v = re.sub(r"^[\s(（\[\{]+|[\s)）\]\}]+$", "", v)
    return v.strip(" ,·-")


def extract_links(lines: list[str]) -> list[dict]:
    """신청·접수 링크(구글폼·네이버폼·공식 URL). 같은 주소는 한 번만 담는다."""
    out: list[dict] = []
    seen: set[str] = set()
    for i, raw in enumerate(lines):
        for m in util.URL_RE.finditer(raw):
            url = m.group(0).rstrip(r".,;:)]}")
            if url in seen:
                continue
            seen.add(url)
            out.append(
                {
                    "url": url,
                    "kind": "form" if util.is_form_url(url) else "web",
                    "line": i + 1,
                    "label": util.clean_label(raw[:m.start()] or "", 30) or "신청 링크",
                }
            )
    return out


def extract_accounts(lines: list[str]) -> list[dict]:
    """입금 계좌 안내. 원문 계좌번호는 담지 않고 끝 4자리만 남긴 마스킹 값만 돌려준다."""
    out: list[dict] = []
    seen: set[str] = set()
    for i, raw in enumerate(lines):
        for m in util.ACCOUNT_RE.finditer(raw):
            digits = re.sub(r"\D", "", m.group(1))
            if len(digits) < 9:  # 전화번호·날짜 같은 짧은 숫자열은 계좌가 아니다
                continue
            if not util.looks_like_account(m.group(1)):
                # 02-123-4567 · 031-123-4567 · 1588-1234 같은 전화번호는 계좌가 아니다.
                continue
            if not re.search(r"계좌|입금|은행|납부|송금|무통장", raw):
                continue
            masked = util.mask_account(m.group(1))
            if masked in seen:
                continue
            seen.add(masked)
            bank = ""
            head = raw[:m.start()]
            bm = list(util.BANK_RE.finditer(head))
            if bm:
                bank = bm[-1].group(1).replace(" ", "")
            else:
                # '○○은행'·'지역농협'처럼 목록에 없는 이름도 잡는다.
                gm = re.search(r"([가-힣○]{2,8})\s*은행", head[-16:])
                if gm:
                    bank = gm.group(1) + "은행"
            out.append(
                {
                    "bank": bank,
                    "masked": masked,
                    "line": i + 1,
                    "note": "원문 계좌 확인",
                }
            )
    return out


def _merge(a: list[str], b: list[str]) -> list[str]:
    out = []
    for x in a + b:
        if x not in out:
            out.append(x)
    return out


def analyze(text: str, base_date: str, title_hint: str = "") -> dict:
    base = dt.date.fromisoformat(base_date)
    lines = util.lines_of(text)
    doc_type_label = classify_doc_type(text)
    title = title_hint or pick_title(lines)
    issuer = pick_issuer(lines)
    deadlines, warnings = build_events(lines, base, title)
    items = extract_items(lines)
    eligibility = _merge(
        extract_lines_by_keywords(lines, ELIG_KW),
        extract_by_section(lines, ("자격", "대상")),
    )
    cautions = _merge(
        extract_lines_by_keywords(lines, CAUTION_KW),
        extract_by_section(lines, ("주의", "유의")),
    )
    contacts = extract_contacts(lines)
    costs, benefits = extract_money(lines)
    venue_info = extract_venue(lines)
    links = extract_links(lines)
    accounts = extract_accounts(lines)

    if not any(it["category"].startswith("서류") or it["category"] == "서류" for it in items):
        warnings.append("제출서류 항목을 찾지 못했습니다 — 원문에 '제출서류·제출물' 표기가 있는지 확인해 주세요")
    if doc_type_label not in ("공모전 요강", "지원사업 공고") and not any(
        it["category"] in ("준비물", "복장") for it in items
    ):
        warnings.append("준비물 항목이 없습니다 — 준비물이 없는 문서일 수 있습니다")

    audience = _audience(eligibility)

    deadlines_kr = [e for e in deadlines if e["is_deadline"]]
    next_deadline = deadlines_kr[0] if deadlines_kr else (deadlines[0] if deadlines else None)
    summary = _summary(title, doc_type_label, audience, deadlines, items, next_deadline, base)

    stats = {
        "deadlines": len(deadlines),
        "hard_deadlines": len(deadlines_kr),
        "items": len(items),
        "documents": sum(1 for i in items if i["category"] == "서류"),
        "supplies": sum(1 for i in items if i["category"] in ("준비물", "복장")),
        "payments": sum(1 for i in items if i["category"] == "납부"),
        "eligibility": len(eligibility),
        "cautions": len(cautions),
    }

    return {
        "base_date": base.isoformat(),
        "document": {
            "doc_type": DOC_TYPE_CODE.get(doc_type_label, "general"),
            "doc_type_label": doc_type_label,
            "title": title,
            "issuer": issuer,
            "audience": audience,
            "venue": venue_info["event"],
            "gathering": venue_info["gathering"],
            "venues": venue_info,
            "links": links,
            "accounts": accounts,
            "summary": summary,
            "sections": find_sections(lines),
            "char_count": len(text),
            "line_count": len([l for l in lines if l.strip()]),
        },
        "deadlines": deadlines,
        "items": items,
        "eligibility": eligibility,
        "cautions": cautions,
        "contacts": contacts,
        "costs": costs,
        "benefits": benefits,
        "warnings": warnings,
        "stats": stats,
    }


def _audience(eligibility: list[str]) -> list[str]:
    """대상 한 줄을 고른다. '대상: ...' 표기를 우선하고, 없으면 첫 자격 문장."""
    for line in eligibility:
        m = re.search(r"(?:대상|자격)\s*[:：]\s*(.{2,60})", line)
        if m:
            return [util.clean_label(m.group(1), 60)]
    for line in eligibility:
        cand = util.clean_label(line, 60)
        if 4 <= len(cand) <= 60:
            return [cand]
    return []


def _summary(title, doc_type_label, audience, deadlines, items, next_deadline, base) -> str:
    parts = [f"{doc_type_label} 「{title}」"]
    if audience:
        parts.append(f"대상은 {audience[0]}입니다.")
    parts.append(f"일정 {len(deadlines)}개, 챙길 항목 {len(items)}개를 찾았습니다.")
    if next_deadline:
        anchor = next_deadline["end"] if next_deadline["is_deadline"] else next_deadline["start"]
        at = (
            next_deadline["end_time"] or next_deadline["start_time"]
            if next_deadline["is_deadline"]
            else next_deadline["start_time"]
        )
        dd = D.d_day(base, anchor)
        when = anchor[5:].replace("-", "/")
        time_part = f" {at}" if at else ""
        parts.append(
            f"가장 가까운 마감은 {when}{time_part} "
            f"{next_deadline['label']}({dd['label']})입니다."
        )
    else:
        parts.append("날짜 일정은 찾지 못했습니다.")
    return " ".join(parts)
