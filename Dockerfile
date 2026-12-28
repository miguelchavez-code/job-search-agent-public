# Playwright's Python image ships Chromium and its system libraries (works on Apple silicon, arm64).
FROM mcr.microsoft.com/playwright/python:v1.47.0-jammy

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    AGENT_CONFIG_DIR=/app/config AGENT_DATA_DIR=/data AGENT_SECRETS_DIR=/secrets \
    PATH=/root/.local/bin:$PATH

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# Claude Code CLI (native installer). Authenticates with CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`.
RUN curl -fsSL https://claude.ai/install.sh | bash && claude --version

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent ./agent
COPY config ./config

ENTRYPOINT ["python", "-m", "agent"]
CMD ["web"]
