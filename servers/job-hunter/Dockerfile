FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir PyYAML==6.0.2 \
    && groupadd --gid 1000 jobhunter \
    && useradd --uid 1000 --gid 1000 --home-dir /app --shell /usr/sbin/nologin jobhunter

WORKDIR /app
COPY jobhunter /app/jobhunter

USER 1000:1000

CMD ["python3", "-m", "jobhunter", "bot"]
