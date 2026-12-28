FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY homecooked_ai ./homecooked_ai
# Exactly the versions in uv.lock, without the dev tools. uv is only borrowed
# for this step and is not part of the image.
RUN --mount=from=ghcr.io/astral-sh/uv:0.11.7,source=/uv,target=/bin/uv \
    UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-editable --no-cache --compile-bytecode

ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
CMD ["homecooked-ai", "serve"]
