FROM python:3.12-slim
ENV TZ=Asia/Shanghai PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chmod=644 main.py feeds.py join_parts.py archive.py media.py index.html ./
EXPOSE 8080
CMD ["uvicorn","main:app","--host","0.0.0.0","--port","8080","--no-access-log"]
