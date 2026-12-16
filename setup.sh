#!/bin/sh
# Start a private WooKeys node. All state lives in this Compose project's volumes.
set -eu
cd "$(dirname "$0")"
case ${1:-} in
  ""|--local) ;;
  *) echo "Usage: sh setup.sh [--local]" >&2; exit 2 ;;
esac
if ! docker compose version >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "Start Docker with the Compose plugin, then run sh setup.sh again." >&2
  exit 1
fi
dc() { docker compose "$@"; }
ts() { dc exec -T tailnet tailscale "$@"; }
model() { dc exec -T ollama ollama "$@"; }
app() { dc exec -T keyboard python server.py "$@"; }
mkdir -p gifs
dc up -d --build
tries=0
until model list >/dev/null 2>&1 && ts version >/dev/null 2>&1 && app ready >/dev/null 2>&1; do
  tries=$((tries + 1))
  if [ "$tries" -ge 60 ]; then
    echo "Startup timed out. Check docker compose logs --tail=30 and try again." >&2
    exit 1
  fi
  sleep 2
done
name=$(app model)
if ! model show "$name" >/dev/null 2>&1; then
  echo "Downloading the local model $name …"
  model pull "$name"
fi
echo "Testing local GIF search and warming up $name …"
app check
if [ "${1:-}" = "--local" ]; then
  echo "Checks passed. Skipped Tailscale configuration. Any existing routes are unchanged."
  exit 0
fi
echo "Follow any sign-in link below. Use the same tailnet as your iPhone."
ts up --hostname=wookeys --accept-dns=false
ts serve --bg http://127.0.0.1:8787
host=$(ts status --json | dc exec -T keyboard python -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
[ -n "$host" ] || { echo "Check MagicDNS and HTTPS in your tailnet." >&2; exit 1; }
printf '\nWooKeys → Tune → Fix with → My server, and WooKeys → GIF search\n'
printf 'Use these same two values in both places. Keep the token private.\nServer  https://%s\nToken   ' "$host"
app token
