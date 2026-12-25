FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip "setuptools>=83.0.0" && \
    pip install -r requirements.txt && \
    pip uninstall -y setuptools wheel pip && \
    rm -rf /usr/local/lib/python3.11/ensurepip

RUN useradd --create-home --shell /bin/bash appuser

COPY config.yaml config_loader.py main.py config_modello.json ./
COPY models/ ./models/

RUN mkdir -p /app/maps && chown appuser:appuser /app/maps
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
