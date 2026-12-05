FROM python:3.12-slim
WORKDIR /app
COPY server /app/server
COPY sim /app/sim
RUN pip install --no-cache-dir -e /app/server -e /app/sim
WORKDIR /app/sim
ENTRYPOINT ["python", "-m", "ki_sim"]
