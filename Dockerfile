FROM python:3.11-slim

WORKDIR /app

# Unbuffered Python output (for Docker logs)
ENV PYTHONUNBUFFERED=1

# Enable web auth mode for Docker (binds OAuth to 0.0.0.0)
ENV WEB_AUTH=true

# Install uv for faster package management
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Built-in Cloudflare tunnel (static binary, matches the build platform's arch)
COPY --from=cloudflare/cloudflared:2026.11.2 /usr/local/bin/cloudflared /usr/local/bin/cloudflared

# Copy dependency files and README (required by pyproject.toml)
COPY pyproject.toml uv.lock README.md ./

# Install dependencies only (not the app itself)
RUN uv sync --frozen

# Copy application
COPY . .

# Remove any existing tokens (user should mount their own)
RUN rm -f token.json

# Expose ports: 8766 for web UI, 8767 for OAuth callback
EXPOSE 8766 8767

# Starts the optional cloudflared tunnel, then the app
CMD ["./docker-entrypoint.sh"]
