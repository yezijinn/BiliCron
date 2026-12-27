ARG WITH_CHANNELS=0
FROM python:3.12-slim AS channels-0
FROM node:22-bookworm-slim AS runtime
FROM channels-0 AS channels-1
COPY --from=runtime /usr/local/bin/node /usr/local/bin/node
RUN pip install --no-cache-dir yt-dlp-ejs==0.9.0 socksio==1.0.0 && node --version
ENV WITH_CHANNELS=1
FROM channels-${WITH_CHANNELS}
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
ARG WITH_DOUYIN=0
RUN if [ "$WITH_DOUYIN" = "1" ]; then \
    apt-get update && apt-get install -y --no-install-recommends chromium fonts-noto-cjk && rm -rf /var/lib/apt/lists/* && \
    pip install --no-cache-dir --target /opt/douyin douyin-dl-cli==2.1.1 playwright==1.56.0; fi
ENV WITH_DOUYIN=${WITH_DOUYIN} DOUYIN_BROWSER=/usr/bin/chromium
COPY --chmod=644 main.py feeds.py join_parts.py archive.py media.py douyin.py channels.py creator_rules.py pacing.py notifications.py index.html ./
EXPOSE 8080
CMD ["uvicorn","main:app","--host","0.0.0.0","--port","8080","--no-access-log"]
