FROM mcr.microsoft.com/devcontainers/python:3.14-bookworm

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

RUN arch="$(dpkg --print-architecture)" \
    && curl -fsSL "https://github.com/duckdb/duckdb/releases/latest/download/duckdb-cli-linux-${arch}.tar.gz" \
       | tar -xz -C /usr/local/bin duckdb \
    && chmod +x /usr/local/bin/duckdb
