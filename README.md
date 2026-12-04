# 챙김 (Chaeng-gim) — 알림장·가정통신문 정리 MCP 서버

유치원·어린이집 알림장(키즈노트), 초등학교 가정통신문(e알리미·하이클래스), 공모전 요강·지원사업 공고
원문(텍스트)을 넣으면 **일정·마감(D-day)·준비물·제출서류·납부**를 정리해
**캘린더 파일(.ics)·구글 캘린더 링크·카톡 공유 문구**까지 돌려주는 MCP 서버입니다.

- 전송 방식: **MCP Streamable HTTP** (`POST /mcp`)
- 의존성: **없음** (Python 3.12 표준 라이브러리만 사용)
- 상태: **무상태** — 입력 원문을 저장하지 않고, 로그에도 남기지 않습니다.
- 재현성: `base_date`를 입력으로 받고, 결과 전체를 해시한 `fingerprint`를 함께 돌려줍니다.
  같은 문서 + 같은 `base_date` → 같은 결과(ICS 파일 바이트까지 동일).

## 도구 4종

| 도구 | 하는 일 |
| --- | --- |
| `parse_notice` | 문서 유형·제목·발신처·대상·요약·감지 개수 |
| `extract_deadlines` | 날짜 정규화(ISO 8601)·기간 묶기·D-day·근거 줄 |
| `build_checklist` | 준비물·서류·납부에 기한 자동 배정, 고정 정렬 (스쿨뱅킹·자동이체는 '잔액 확인', 계좌이체는 '확인증 보관') |
| `export_ics_calendar` | RFC 5545 ICS · 구글 캘린더 링크 · 카톡 문구 (여러 날 기간 일정은 마지막 날까지) |

파이프라인: `parse_notice → extract_deadlines → build_checklist → export_ics_calendar`
(각 도구는 독립 실행 가능하고, 앞 도구의 결과를 `analysis`로 넘길 수 있습니다.)

## 실행

```bash
# 표준 입력/출력(stdio) MCP
python3 -m chaenggim.server

# Streamable HTTP (기본 포트 8000, PORT 환경변수로 변경)
python3 -m chaenggim.server --http --port 8000
```

컨테이너:

```bash
docker build -t chaenggim-mcp .
docker run -p 8000:8000 chaenggim-mcp
```

## 확인

```bash
curl -s http://localhost:8000/health
curl -s -X POST http://localhost:8000/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -s -X POST http://localhost:8000/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"extract_deadlines","arguments":{"text":"<안내문 원문>","base_date":"2026-12-01"}}}'
```

## 검증

```bash
python3 run_tests.py     # 시나리오 5종 × 5회 재실행, 지문·ICS 바이트 동일성, MCP stdio/HTTP 왕복
```

심사·시연용 샘플 문서 5종은 `samples/`에 있으며 모두 **가상 문서**입니다(실명·실제 기관·개인정보 없음).

- s1 유치원 가정통신문(현장학습)
- s2 공모전 요강
- s3 지자체 지원사업 공고
- s4 어린이집 알림장(키즈노트 스타일 — 견학·하원 변경·투약의뢰서·보육료 자동이체)
- s5 초등학교 가정통신문(e알리미 스타일 — 방과후 수강신청·스쿨뱅킹 출금·현장체험학습)

## v1.1 변경 사항

- 어린이집(키즈노트·하이클래스)·초등학교(e알리미) 문서 어휘 확장: 알림장·등원·하원·등교·하교·방과후·돌봄·스쿨뱅킹·CMS·수익자부담경비·교외체험학습 등
- `○○초`처럼 줄여 쓴 기관명 인식
- 납부 안내 구분: 스쿨뱅킹·자동이체·CMS → "출금일 전 계좌 잔액 확인", 계좌이체·현금 → "입금 후 확인증 보관"
- 기간 일정(`12/07~12/18`)을 캘린더에 **시작일~마지막 날**로 담도록 수정(기존에는 시작일 하루)
- "12월 2주차"·"10. 12월 …" 같은 번호·주차 표기를 날짜로 잘못 읽지 않도록 보정

## 범위와 한계

- 입력은 **텍스트**입니다. 스캔 PDF·사진 OCR은 범위 밖이며, 채팅에 텍스트로 붙여넣는 흐름을 전제로 합니다.
- 주말·공휴일 보정은 하지 않습니다(문서에 적힌 날짜를 그대로 신뢰하고, 요일이 어긋나면 경고만 남깁니다).
- 표만으로 된 문서는 표 구조 대신 줄 단위로 읽습니다.
- 기관·학급 이름과 계좌·전화번호는 샘플에서 `○○`, `031-000-0000` 같은 자리표시자로만 씁니다.
