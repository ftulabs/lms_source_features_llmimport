FROM python:3.11-slim

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml ./
COPY src ./src

RUN uv pip install --system --no-cache .

EXPOSE 8000

CMD ["uvicorn", "llmimport.server:app", "--host", "0.0.0.0", "--port", "8000"]
