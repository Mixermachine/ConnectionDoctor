# ConnectionDoctor server image.
#
# Order matters and is deliberate (plan §7b): copy `pyproject.toml` first, install runtime deps,
# *then* copy sources and install the package with --no-deps. Copying the package spec before the
# sources keeps the dependency layer cached while the source layer churns, and ensures
# setuptools.packages.find() sees a real package tree at build time.

FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml ./
COPY README.md ./
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir \
        "aiohttp>=3.10.0" \
        "aiosqlite>=0.20.0" \
        "pydantic-settings>=2.5.0" \
        "python-dotenv>=1.0.0"

COPY config/ ./config/
COPY src/ ./src/
COPY tools/ ./tools/

RUN pip install --no-cache-dir --no-deps .

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CD_DATA_DIR=/app/data \
    CD_API_HOST=0.0.0.0 \
    CD_API_PORT=8180 \
    CD_UDP_PORT=8443

# Non-root, matching the chart's fsGroup/securityContext (uid/gid 10001).
RUN groupadd --gid 10001 cd && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin cd && \
    mkdir -p /app/data && chown -R 10001:10001 /app/data
USER 10001:10001

EXPOSE 8180
EXPOSE 8443/udp

CMD ["python", "-m", "src.main"]
