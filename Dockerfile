# PaperTech-GraphRAG production container (Streamlit UI + Monitoring sidecar)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONPATH=/app/src \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_SERVER_ADDRESS=0.0.0.0 \
    STREAMLIT_SERVER_PORT=8501

WORKDIR /app

COPY requirements-rag.txt requirements-pdf.txt ./
RUN pip install --no-cache-dir -r requirements-rag.txt -r requirements-pdf.txt

COPY app.py .env.example ./
COPY src/ ./src/
COPY scripts/ ./scripts/
COPY artifacts/exports/ ./artifacts/exports/
COPY artifacts/eval/dataset-policy.json ./artifacts/eval/dataset-policy.json

RUN useradd --create-home --shell /bin/bash papertech \
    && mkdir -p /app/data /app/database /app/.cache \
    && chown -R papertech:papertech /app

USER papertech

EXPOSE 8501 9108

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3)" || exit 1

CMD ["python", "-X", "utf8", "-m", "streamlit", "run", "app.py", "--server.address", "0.0.0.0", "--server.port", "8501"]
