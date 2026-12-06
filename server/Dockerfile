FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
WORKDIR /app
COPY pyproject.toml .
COPY ki_heizung ki_heizung
COPY config.example.yaml /app/config.example.yaml
RUN pip install --no-cache-dir . && mkdir -p /app/data
VOLUME /app/data
CMD ["python", "-m", "ki_heizung.service", "--config", "/app/config.yaml"]
