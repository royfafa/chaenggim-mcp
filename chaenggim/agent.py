"""에이전트 계층: 사용자 문장을 받아 도구를 골라 실행하고 답변을 만든다.

LLM 없이도 동작하는 결정적 라우터다. 빌더에서는 이 라우터를 모델의 도구 호출로
대체하거나 그대로 두고 문장 다듬기만 모델에 맡길 수 있다.
"""

from __future__ import annotations

import os
import re

from . import tools
from .render import reply_markdown

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.path.join(os.path.dirname(HERE), "samples")

SAMPLES = [
    ("1", "s1_유치원_가정통신문.txt", "유치원 가정통신문(현장학습)"),
    ("2", "s2_공모전_요강.txt", "공모전 요강"),
    ("3", "s3_지원사업_공고.txt", "지자체 지원사업 공고"),
    ("4", "s4_어린이집_알림장.txt", "어린이집 알림장(키즈노트)"),
    ("5", "s5_초등학교_가정통신문.txt", "초등학교 가정통신문(e알리미)"),
]

GUIDE = (
    "안내문·공고문 원문을 붙여넣어 주세요. 그러면 일정·마감 D-day·준비물·제출서류·주의사항을 "
    "정리하고 캘린더 파일(.ics)까지 만들어 드립니다.\n\n"
    "· 유치원·어린이집 알림장(키즈노트), 초등학교 가정통신문(e알리미·하이클래스), "
    "공모전 요강·지원사업 공고까지 모두 됩니다.\n"
    "· 예시로 보기: `샘플1` (유치원 가정통신문), `샘플2` (공모전 요강), `샘플3` (지원사업 공고), "
    "`샘플4` (어린이집 알림장), `샘플5` (초등학교 가정통신문)\n"
    "· 기준일을 바꾸려면: `기준일 2026-12-01` 처럼 함께 적어 주세요."
)


# 시연 '안내문 비교' 탭용 수정본 — 샘플4를 v1.2 검증과 같은 편집으로 바꿔 둔다.
# 이 편집은 샘플4에만 정의된 것이다(다른 샘플에 같은 문구가 우연히 있어도 적용하지 않는다).
REVISED_SAMPLE = "4"
REVISED_EDITS = (
    ("2026. 12. 10.(목) 09:30 ~ 14:00", "2026. 12. 11.(금) 10:00 ~ 15:00"),
    ("수원 어린이생태체험관 (집결: 어린이집 앞 주차장 09:10)",
     "수원 자연학습원 (집결: 어린이집 정문 09:20)"),
    ("320,000원", "350,000원"),
    (", 개인 우비", ""),
    ("알레르기 조사서 1부", "알레르기 조사서 1부, 비상연락처 확인서 1부"),
    ("12. 17.(목)로 순연", "12. 18.(금)로 순연"),
)


def load_sample(n: str, revised: bool = False) -> tuple[str, str, bool]:
    """샘플 원문과 표시 이름, 그리고 수정본이 실제로 만들어졌는지(적용 여부)를 돌려준다.

    수정본 편집(REVISED_EDITS)은 샘플4에만 정의되어 있다. 편집이 하나도 적용되지 않은
    샘플에 '수정본'이라는 이름을 붙이면 원문과 다른 문서처럼 보이므로, 실제로 바뀐 경우에만 붙인다.
    """
    for key, fname, label in SAMPLES:
        if key == n:
            with open(os.path.join(SAMPLE_DIR, fname), encoding="utf-8") as f:
                body = f.read()
            applied = 0
            if revised and key == REVISED_SAMPLE:
                patched = body
                for before, after in REVISED_EDITS:
                    if before in patched:
                        patched = patched.replace(before, after)
                        applied += 1
                body = patched
            if applied:
                label = label + " 수정본"
            return body, label, bool(applied)
    raise FileNotFoundError(n)


def sample_menu() -> str:
    lines = ["샘플 문서로 바로 확인해 볼 수 있어요."]
    for key, _, label in SAMPLES:
        lines.append(f"- `샘플{key}` — {label}")
    return "\n".join(lines)


def respond(text: str, base_date: str | None = None) -> dict:
    raw = (text or "").strip()
    if not raw:
        return {"reply": GUIDE, "result": None}

    m = re.fullmatch(r"(?:샘플\s*)?([1-5])\s*(?:번)?", raw)
    if m:
        body, label, _applied = load_sample(m.group(1))
        result = tools.run_all({"text": body, "base_date": base_date, "title_hint": ""})
        return {"reply": reply_markdown(result), "result": result, "sample": label}

    if raw in ("샘플", "목록", "도움말", "help"):
        return {"reply": sample_menu(), "result": None}

    bm = re.search(r"기준일\s*(\d{4}-\d{2}-\d{2})", raw)
    if bm:
        base_date = bm.group(1)
        raw = raw.replace(bm.group(0), " ").strip()

    looks_like_notice = len(raw) >= 60 and bool(re.search(r"\d{1,2}\s*[.월/]\s*\d{1,2}", raw))
    if not looks_like_notice:
        return {"reply": GUIDE, "result": None}

    result = tools.run_all({"text": raw, "base_date": base_date})
    if not result.get("ok"):
        err = result.get("error", {})
        return {"reply": f"문서를 읽지 못했습니다: {err.get('message', '')}", "result": result}
    return {"reply": reply_markdown(result), "result": result}
