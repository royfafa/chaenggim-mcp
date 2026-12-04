FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

# 표준 라이브러리만 사용 → pip install 없음(빌드 실패 지점 최소화)
COPY --chown=10001:10001 chaenggim ./chaenggim
COPY --chown=10001:10001 samples ./samples

# 비root(숫자 UID) 실행 — 이미지에 계정 도구가 없어도 빌드가 깨지지 않는다
USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/health',timeout=2)"

CMD ["sh", "-c", "exec python -m chaenggim.server --http --port ${PORT:-8000}"]
