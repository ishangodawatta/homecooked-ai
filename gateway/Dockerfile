FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY homecooked_ai ./homecooked_ai
RUN pip install --no-cache-dir . && rm -rf /root/.cache

ENV PYTHONUNBUFFERED=1
CMD ["homecooked-ai", "serve"]
