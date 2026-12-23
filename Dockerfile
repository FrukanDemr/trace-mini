FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_HOST=0.0.0.0 \
    OTLP_HOST=0.0.0.0 \
    TRACE_DB_PATH=/data/trace-mini.sqlite3
WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --create-home trace-mini \
    && mkdir -p /data \
    && chown -R trace-mini:trace-mini /data /app
COPY --chown=trace-mini:trace-mini . .
USER trace-mini
EXPOSE 8080 4317 4318
CMD ["python", "server.py"]
