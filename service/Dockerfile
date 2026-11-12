FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# todos los modulos del servicio: una lista fija se olvida al anadir uno
# nuevo (telemetry, policy, ask, mcp_http) y la imagen arranca rota.
COPY *.py ./

EXPOSE 8084

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${KB_PORT:-8084}"]
