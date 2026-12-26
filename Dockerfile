# Imagem da API para o Google Cloud Run.
# O build-deploy copia este arquivo para a branch `deploy`, que já traz a API e o banco
# (build/fomenta.duckdb, build/tabelas, build/manifest.json). O Cloud Run, ligado ao GitHub,
# monta a imagem a cada push nessa branch.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt uvicorn==0.54.0

COPY api ./api
COPY build/fomenta.duckdb build/manifest.json ./build/
COPY build/tabelas ./build/tabelas

# Um processo só: a instância do Cloud Run tem 1 vCPU e o DuckDB já usa as threads dela.
CMD ["sh", "-c", "exec uvicorn api.cloudrun:app --host 0.0.0.0 --port ${PORT} --workers 1 --no-access-log"]
