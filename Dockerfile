FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir -U yt-dlp curl_cffi

WORKDIR /app
COPY tiktok_bridge.py .

ENV PYTHONUNBUFFERED=1
CMD ["python", "tiktok_bridge.py"]
