# One image for both services in docker-compose.yml: the scheduler (runs the bot
# every weekday) and the dashboard. API keys are never baked in; compose passes .env.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/New_York \
    DATA_DIR=/data \
    LOG_TO_STDOUT=1

# tzdata: log timestamps in New York time, the market's clock
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN useradd --create-home --uid 1000 bot \
 && mkdir -p /data \
 && chown bot:bot /data
USER bot
VOLUME /data

CMD ["python", "scheduler.py"]
