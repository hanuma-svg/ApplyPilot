FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PLAYWRIGHT_BROWSERS_PATH=/opt/pw
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . \
 && pip install --no-deps python-jobspy \
 && pip install pydantic tls-client requests markdownify regex curl_cffi
# Chromium is only needed for Workday/smart-extract scraping and description fallback
# (JobSpy results already include descriptions). Off by default to keep the image small:
#   docker build --build-arg INSTALL_BROWSER=1 .
ARG INSTALL_BROWSER=0
RUN if [ "$INSTALL_BROWSER" = "1" ]; then apt-get update && apt-get install -y --no-install-recommends libatomic1 && playwright install --with-deps chromium && rm -rf /var/lib/apt/lists/*; fi
# Data lives in a mounted volume; mount it at /data
ENV APPLYPILOT_DIR=/data
CMD ["python", "-m", "applypilot", "serve"]
