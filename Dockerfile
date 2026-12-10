FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .

EXPOSE 7860

CMD ["uv", "run", "--no-project", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "7860"]
