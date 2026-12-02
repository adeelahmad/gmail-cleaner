#!/bin/sh
# Starts the optional built-in Cloudflare tunnel, then the app.
#   TUNNEL_TOKEN             -> named tunnel (hostnames configured in the Cloudflare dashboard)
#   CLOUDFLARE_QUICK_TUNNEL  -> "true" for a throwaway *.trycloudflare.com URL (printed in logs)
set -e

PORT="${PORT:-8766}"

run_tunnel() {
  # Restart cloudflared if it exits so a network blip doesn't take the tunnel down for good.
  while true; do
    "$@" || true
    echo "cloudflared exited; restarting in 5s" >&2
    sleep 5
  done
}

if [ -n "$TUNNEL_TOKEN" ]; then
  # cloudflared reads TUNNEL_TOKEN from the environment; keeping it off argv hides it from ps.
  run_tunnel cloudflared tunnel --no-autoupdate run &
elif [ "$CLOUDFLARE_QUICK_TUNNEL" = "true" ]; then
  run_tunnel cloudflared tunnel --no-autoupdate --url "http://localhost:${PORT}" &
fi

exec uv run python main.py
