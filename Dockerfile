FROM python:3.12-slim
# Debian security updates the base image does not include yet (container scan, 2026-12-13; docs/OPERATIONS.md,
# "Container image scanning"). Only the packages with fixed HIGH/CRITICAL findings are upgraded: glibc
# (CVE-2026-136270), OpenSSL (CVE-2026-107494, CVE-2026-124709) and zstd (CVE-2026-124851). Drop a package
# from this list once the base image ships the fixed version.
RUN apt-get update \
 && apt-get install -y --no-install-recommends --only-upgrade \
      libc6 libc-bin libssl3t64 openssl openssl-provider-legacy libzstd1 \
 && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# Keep tool caches out of the copied source tree so checks never write into /app.
ENV RUFF_CACHE_DIR=/tmp/ruff-cache PYTEST_ADDOPTS="-o cache_dir=/tmp/pytest-cache"
WORKDIR /app
COPY requirements.lock requirements-dev.lock ./
RUN pip install --no-cache-dir -r requirements-dev.lock
RUN useradd --create-home --uid 10001 appuser
COPY --chown=appuser:appuser . .
USER appuser
EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
