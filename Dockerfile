FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    TKF_HOST=0.0.0.0 \
    TKF_PORT=8000 \
    TKF_DB_PATH=/app/data/timber_kiln.sqlite3 \
    TKF_EXPORT_DIR=/app/data/exports \
    TKF_CONFIG_DIR=/app/configs

COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests
COPY README.md pyproject.toml ./

RUN mkdir -p /app/data /app/data/exports

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"

CMD ["python3", "-m", "timber_kiln_feats.server"]
