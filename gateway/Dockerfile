# Written for Docker's older builder too, which Compose uses where buildx is
# missing: no RUN --mount.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY homecooked_ai ./homecooked_ai
# Exactly the versions in uv.lock, without the dev tools.
RUN UV_PYTHON_DOWNLOADS=never uv sync --locked --no-dev --no-editable --no-cache --compile-bytecode

FROM python:3.12-slim
WORKDIR /app
# The same path as in the build stage: a virtual environment cannot be moved.
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
CMD ["homecooked-ai", "serve"]
