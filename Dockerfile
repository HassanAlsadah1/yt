# أداة PO Token (تخلي طلبات السيرفر تشبه متصفح حقيقي عند يوتيوب)
FROM brainicism/bgutil-ytdlp-pot-provider:latest AS pot

FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -U "yt-dlp[default]" deno bgutil-ytdlp-pot-provider fastapi uvicorn
COPY --from=pot /usr/local/bin/node /usr/local/bin/node
COPY --from=pot /app /pot
WORKDIR /app
COPY app.py .
ENV PYTHONUNBUFFERED=1 MALLOC_ARENA_MAX=2
# نشغّل خادم PO Token بالخلفية (لو فشل يكمل السيرفر عادي)
CMD ["sh", "-c", "(cd /pot && node --max-old-space-size=150 build/main.js || echo 'pot server failed') & uvicorn app:app --host 0.0.0.0 --port ${PORT:-10000}"]
