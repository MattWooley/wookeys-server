#!/bin/sh
# Start a private WooKeys node. All state lives in this Compose project's volumes.
set -eu
cd "$(dirname "$0")"
case ${1:-} in
  ""|--local|--key) ;;
  *) echo "Usage: sh setup.sh [--local | --key]" >&2; exit 2 ;;
esac
if ! docker compose version >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "Start Docker with the Compose plugin, then run sh setup.sh again." >&2
  exit 1
fi
dc() { docker compose "$@"; }
ts() { dc exec -T tailnet tailscale "$@"; }
model() { dc exec -T ollama ollama "$@"; }
app() { dc exec -T keyboard python server.py "$@"; }
# Smart GIF search is optional and uses your own Anthropic API key. Asked once (again with --key), kept in .env.
ask_key() {
  [ -t 0 ] || return 0
  if [ "${1:-}" != "--key" ] && grep -q '^ANTHROPIC_API_KEY=' .env 2>/dev/null; then return 0; fi
  printf '\nOptional: smart GIF search. Claude rewrites each search and picks the best GIFs, billed to your own\n'
  printf 'Anthropic API key (https://console.anthropic.com/settings/keys). Search terms and GIF frames go to Anthropic.\n'
  trap 'stty echo 2>/dev/null; exit 130' INT
  while :; do
    printf 'Paste the key, or press Enter to skip: '
    stty -echo 2>/dev/null || true
    IFS= read -r key || key=
    stty echo 2>/dev/null || true
    printf '\n'
    case $key in
      *[!A-Za-z0-9_-]*) echo "That doesn't look like an API key. Try again." ;;
      *) break ;;
    esac
  done
  trap - INT
  old=$(umask); umask 077
  { grep -v '^ANTHROPIC_API_KEY=' .env 2>/dev/null || true; printf 'ANTHROPIC_API_KEY=%s\n' "$key"; } > .env.new
  mv .env.new .env
  umask "$old"
  if [ -n "$key" ]; then echo "Saved. Smart GIF search is on."; else echo "Skipped. Run sh setup.sh --key to add one later."; fi
}
ask_key "${1:-}"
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
