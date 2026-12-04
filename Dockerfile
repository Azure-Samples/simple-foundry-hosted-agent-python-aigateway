FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

ARG UV_INDEX_URL=https://packagefeedproxy.microsoft.io/pypi/simple/
ARG UV_DEFAULT_INDEX=https://packagefeedproxy.microsoft.io/pypi/simple/
ARG PIP_INDEX_URL=https://packagefeedproxy.microsoft.io/pypi/simple/

WORKDIR /app

COPY . .

RUN uv sync --frozen --no-dev

EXPOSE 8088

CMD ["uv", "run", "--frozen", "--no-dev", "python", "main.py"]
