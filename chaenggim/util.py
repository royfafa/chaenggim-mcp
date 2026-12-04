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


def quote(line: str, limit: int = 120) -> str:
    s = line.strip()
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"
    return s
