# SkillScreen Text Service - Production Dockerfile
# Runs the same app as Dockerfile.dev, without auto-reload and not as root.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY requirements_simple.txt .
RUN pip install --no-cache-dir -r requirements_simple.txt

COPY . .

RUN useradd --create-home app && \
    mkdir -p logs uploads reports && \
    chown -R app:app /app
USER app

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://localhost:' + os.getenv('PORT', '8080') + '/health')"

# Interviews are kept in memory, so more than one worker would lose them between requests.
CMD ["sh", "-c", "exec uvicorn simple_fastapi_app:app --host 0.0.0.0 --port ${PORT:-8080}"]
