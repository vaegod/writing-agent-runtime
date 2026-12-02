FROM node:20-slim AS frontend-build

WORKDIR /build/frontend
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AGENT_OFFLINE=true

WORKDIR /app

COPY requirements-agent-verified.txt ./
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir -r requirements-agent-verified.txt

COPY agent_runtime/ ./agent_runtime/
COPY skills/ ./skills/
COPY ["本机规则.md", "投稿指南_腾讯文档_清洗版.md", "./"]
COPY scripts/run_v2_container.py ./scripts/run_v2_container.py
COPY --from=frontend-build /build/frontend/dist/ ./frontend/dist/

RUN groupadd --system app \
    && useradd --system --gid app --home-dir /app app \
    && install -d -o app -g app /app/.agent_v2 /app/短篇

USER app
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import json, sys, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/api/v2/health', timeout=3); j = json.load(r); sys.exit(0 if j.get('status') == 'ok' and j.get('database') == 'ok' and j.get('worker_alive') else 1)"]

CMD ["python", "scripts/run_v2_container.py"]
