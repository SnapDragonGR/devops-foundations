FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    XDG_CACHE_HOME=/tmp/cache

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz0b \
        libcairo2 \
        libgdk-pixbuf-2.0-0 \
        shared-mime-info \
        fonts-liberation \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir PyYAML==6.0.2 Jinja2==3.1.6 weasyprint==63.1 \
    && groupadd --gid 1000 jobhunter \
    && useradd --uid 1000 --gid 1000 --home-dir /app --shell /usr/sbin/nologin jobhunter

WORKDIR /app
COPY jobhunter /app/jobhunter

USER 1000:1000

CMD ["python3", "-m", "jobhunter", "bot"]
