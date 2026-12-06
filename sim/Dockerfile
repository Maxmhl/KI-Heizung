FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Europe/Berlin
WORKDIR /app
COPY server /app/server
COPY sim /app/sim
COPY deploy/truenas/sim-server-config.yaml /app/sim-server-config.example.yaml
RUN pip install --no-cache-dir -e /app/server -e /app/sim
WORKDIR /app/sim
EXPOSE 8090
ENTRYPOINT ["python", "-m", "ki_sim"]
CMD ["web", "--host", "0.0.0.0", "--port", "8090"]
