# Imagem única do backend do Cognus (spec 019): API FastAPI e servidor MLflow.
# O Ollama NÃO roda aqui: fica no Mac (GPU Metal) e a imagem fala com host.docker.internal.
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /uvx /bin/

# libgomp1: ctranslate2/onnxruntime (Whisper e voz Piper). curl: healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 curl tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    HF_HOME=/cache/hf \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app
ARG EXTRAS="--extra api --extra audio --extra postgres --extra voice --extra auth"

# Dependências primeiro (camada em cache enquanto o uv.lock não muda).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project $EXTRAS

# Código instalado em modo editável a partir de /app/src: ROOT (= /app) aponta para a raiz,
# onde ficam data/ (catálogo de exercícios, avaliações) e o volume .cache/.
COPY src ./src
COPY data ./data
RUN uv sync --frozen $EXTRAS

EXPOSE 8001 5001
CMD ["rag-cognus", "api", "--host", "0.0.0.0", "--port", "8001"]
