FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

# 표준 라이브러리만 사용 → pip install 없음(빌드 실패 지점 최소화)
COPY chaenggim ./chaenggim
COPY samples ./samples

RUN useradd -m -u 10001 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/health',timeout=2)"

CMD ["sh", "-c", "exec python -m chaenggim.server --http --port ${PORT:-8000}"]
