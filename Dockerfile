FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PLAYWRIGHT_BROWSERS_PATH=/opt/pw
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . \
 && pip install --no-deps python-jobspy \
 && pip install pydantic tls-client requests markdownify regex \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*
# Data lives in a mounted volume; mount it at /data
ENV APPLYPILOT_DIR=/data
CMD ["python", "-m", "applypilot", "serve"]
