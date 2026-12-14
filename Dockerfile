FROM python:3.12-slim

WORKDIR /srv
COPY app/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements.txt

COPY app ./app
COPY scripts ./scripts
COPY LICENSE NOTICE ./

# 資料庫與備份放在掛進來的資料夾，映像本身不含任何資料
RUN mkdir -p /data /backup && chown 1000:1000 /data /backup
ENV GATEWAY_DB=/data/gateway.db \
    GATEWAY_BACKUP_DIR=/backup \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 1000:1000
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

# 只開一個行程：額度預扣、登入次數限制都在行程內處理，不要加 --workers
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
