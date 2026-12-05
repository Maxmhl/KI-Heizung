FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml .
COPY ki_heizung ki_heizung
RUN pip install --no-cache-dir .
VOLUME /app/data
CMD ["python", "-m", "ki_heizung.service", "--config", "/app/config.yaml"]
