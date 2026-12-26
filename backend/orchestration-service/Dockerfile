FROM python:3.10-slim

WORKDIR /app

# ---- Install service-specific requirements ----
COPY ./requirements.txt /service-requirements.txt
RUN pip install --no-cache-dir -r /service-requirements.txt

COPY . /app

CMD ["sh", "-c", "uvicorn orchestration:app --host 0.0.0.0 --port ${PORT:-8080}"]