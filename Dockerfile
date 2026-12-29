FROM python:3.9-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY core.py .
COPY blueprints/ blueprints/
COPY crypto_utils.py .
COPY cloud115.py .
COPY wechat_work.py .
COPY douban.py .
COPY baidu_forum.py .
COPY bt0_library.py .
COPY forum_monitor.py .
COPY split_seeds.py .
COPY transfer_history.py .
COPY jellyfin.py .
COPY emby.py .
COPY guest_access.py .
COPY litepan.py .
COPY moviepilot.py .
COPY qbittorrent.py .
COPY subscription.py .
COPY media/ media/
COPY static/ static/
COPY templates/ templates/
COPY VERSION .

VOLUME /app/data

EXPOSE 3698

CMD ["python", "app.py"]
