FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    EMA2_HOST=0.0.0.0 \
    EMA2_PORT=8000 \
    EMA2_DB_PATH=/app/data/elder_meal_ab.sqlite3 \
    EMA2_CONFIG_DIR=/app/configs \
    EMA2_EXPORT_DIR=/app/data/exports

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY docs ./docs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data/exports

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
  CMD ["python3", "-c", "import urllib.request, sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"]

CMD ["python3", "-m", "elder_meal_ab.server"]
