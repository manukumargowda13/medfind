FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MEDIFIND_DATA_DIR=/data

WORKDIR /app

# Run the web process as a non-root user.
RUN groupadd --system app && \
    useradd --system --gid app --home-dir /app app && \
    mkdir -p /data && \
    chown -R app:app /app /data

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tesseract-ocr && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app app.py wsgi.py demo_pharmacies.json ./

USER app

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT','5000') + '/healthz',timeout=4).close()"

CMD ["sh", "-c", "gunicorn --workers=1 --threads=4 --timeout=120 --access-logfile - --error-logfile - --bind=0.0.0.0:${PORT:-5000} wsgi:app"]
