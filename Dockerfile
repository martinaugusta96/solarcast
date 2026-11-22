# One image, one module: python -m solarcast.cli {forecast|train|ingest|evaluate}
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Singapore
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.yaml forecast.py train_bias.py ingest_ground.py evaluate_forecast.py ./
COPY solarcast ./solarcast

# In Cloud Run, SOLARCAST_STORAGE_ROOT points at the bucket, e.g. gs://my-bucket/solarcast
ENTRYPOINT ["python", "-m", "solarcast.cli"]
CMD ["forecast"]
