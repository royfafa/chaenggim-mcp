"""공통 유틸: 정규화, 라벨 정리, 정규 JSON, 지문(fingerprint)."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

BULLET_CHARS = "-•○◦·▪▫□■▶►*∙‧ㆍ‣⁃"
BULLET_RE = re.compile("^[" + re.escape(BULLET_CHARS) + r"\s]+")
NUMBERING_RE = re.compile(r"^(?:\d{1,2}[).]|[①-⑳]|[가-하][).])\s*")
TRAIL_RE = re.compile(r"[\s:：,，·∙\-–—~∼]+$")
KOREAN_RE = re.compile(r"[가-힣]")


def normalize(text: str) -> str:
    """NFKC 정규화 + 줄바꿈/공백 정리. 원문 위치 계산 전에 한 번만 적용한다."""
    t = unicodedata.normalize("NFKC", text)
    t = t.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"[ \t]+", " ", t)
    return t


def lines_of(text: str) -> list[str]:
    return normalize(text).split("\n")


def strip_marker(s: str) -> str:
    s = s.strip()
    s = BULLET_RE.sub("", s)
    s = NUMBERING_RE.sub("", s)
    s = s.strip()
    return s


def clean_label(s: str, limit: int = 40) -> str:
    s = strip_marker(s)
    s = re.sub(r"^\[[^\]]{0,24}\]\s*", "", s)
    s = re.sub(r"^\(([월화수목금토일])\)\s*", "", s)
    s = TRAIL_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s)
    if len(s) > limit:
        s = s[:limit].rstrip()
    return s.strip()


def has_korean(s: str, n: int = 2) -> bool:
    return len(KOREAN_RE.findall(s)) >= n


def canon(obj) -> str:
    """정렬된 키·고정 구분자의 정규 JSON. 해시/비교의 기준."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(obj) -> str:
    return "sha256:" + hashlib.sha256(canon(obj).encode("utf-8")).hexdigest()[:16]


def short_fp(fp: str) -> str:
    return fp.split(":", 1)[-1][:8]


PHONE_RE = re.compile(r"(?<!\d)(0\d{1,2}-\d{3,4}-\d{4})(?!\d)")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
AMOUNT_RE = re.compile(r"([0-9][0-9,]{0,12})\s*(만\s*원|원)")

# 신청·접수 링크(구글폼·네이버폼·공식 안내 페이지). 괄호·따옴표 직전에서 끊는다.
URL_RE = re.compile(r"https?://[^\s<>\"'`()\[\]{}]+[^\s<>\"'`()\[\]{}.,;:!?]")
FORM_HOSTS = (
    "forms.gle", "docs.google.com/forms", "forms.office.com", "form.naver.com",
    "naver.me", "bit.ly", "tally.so", "typeform.com", "survey",
)

# 계좌번호: 123-456-789012 · 302-1234-5678-91 · 110-1234-567890 같은 3~5마디 숫자
# (하이픈/공백). 4마디 이상 계좌도 끝 4자리만 남기도록 마디 수를 제한하지 않는다.
ACCOUNT_RE = re.compile(r"(?<!\d)(\d{2,6}(?:[- ]\d{2,7}){2,4})(?!\d)")
# 전화번호 지역번호·대표번호 — 계좌번호로 보지 않는다.
PHONE_AREAS = {
    "02", "031", "032", "033", "041", "042", "043", "044",
    "051", "052", "053", "054", "055", "061", "062", "063", "064",
    "070", "080", "010", "011", "016", "017", "018", "019",
}
PHONE_REPRESENTATIVE_RE = re.compile(r"^1[5-9]\d{2}$")
DATE_LIKE_RE = re.compile(r"^(?:19|20)\d{2}[-./ ]\d{1,2}[-./ ]\d{1,2}$")
BANK_RE = re.compile(
    r"(KB국민|국민|신한|우리|하나|NH농협|농협|IBK기업|기업|카카오뱅크|토스뱅크|케이뱅크|"
    r"SC제일|씨티|수협|대구|부산|경남|광주|전북|제주|새마을|우체국|산업)\s*은행?"
)


def parse_amount(number: str, unit: str) -> int:
    n = int(number.replace(",", ""))
    if unit.replace(" ", "") == "만원":
        n *= 10000
    return n


def when_text(ev: dict) -> str:
    """일정 하나를 한 줄 표기로 만든다. 예: 2026-12-09 09:00~15:30 · 2026-12-07~2026-12-18"""
    start = ev["start"] + (" " + ev["start_time"] if ev.get("start_time") else "")
    end_date = ev.get("end") or ev["start"]
    end_time = ev.get("end_time")
    if end_date != ev["start"]:
        tail = end_date + (" " + end_time if end_time else "")
        return f"{start}~{tail}"
    if end_time and end_time != ev.get("start_time"):
        return f"{start}~{end_time}"
    return start


def is_form_url(url: str) -> bool:
    low = url.lower()
    return any(h in low for h in FORM_HOSTS)


def is_phone_number(text: str) -> bool:
    """02-123-4567 · 031-123-4567 · 010-1234-5678 · 1588-1234 같은 전화번호인지."""
    parts = [p for p in re.split(r"[-\s]+", (text or "").strip()) if p]
    if len(parts) < 2:
        return False
    head = parts[0]
    if head in PHONE_AREAS:
        return True
    if len(head) == 4 and PHONE_REPRESENTATIVE_RE.match(head):
        return True
    return False


def looks_like_account(text: str) -> bool:
    """계좌번호로 볼 수 있는 숫자열인지(전화번호·날짜·짧은 숫자는 제외)."""
    s = (text or "").strip()
    if is_phone_number(s) or DATE_LIKE_RE.match(s):
        return False
    return len(re.sub(r"\D", "", s)) >= 9


def mask_accounts_in(text: str) -> str:
    """문장 안의 계좌번호를 모두 끝 4자리만 남긴 값으로 바꾼다(근거 인용·시연 응답 공통)."""
    if not text:
        return text

    def _sub(m: re.Match) -> str:
        found = m.group(0)
        return mask_account(found) if looks_like_account(found) else found

    return ACCOUNT_RE.sub(_sub, text)


def mask_account(account: str) -> str:
    """계좌번호는 끝 4자리만 남기고 가린다(도구 응답에 원문 계좌를 남기지 않는다)."""
    digits = re.sub(r"\D", "", account or "")
    if len(digits) <= 4:
        return "*" * len(digits)
    keep_from = len(digits) - 4
    out, seen = [], 0
    for ch in account:
        if ch.isdigit():
            seen += 1
            out.append(ch if seen > keep_from else "*")
        else:
            out.append(ch)
    return "".join(out)


def quote(line: str, limit: int = 120) -> str:
    """근거 인용문. 계좌번호는 원문을 남기지 않고 마스킹한 뒤 자른다."""
    s = mask_accounts_in(line.strip())
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s
