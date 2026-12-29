#!/usr/bin/env bash
# Teste le connecteur publié en HTTPS et copie son secret dans le presse-papiers.
#
#   deploy/connector-url.sh
#
# Lit l'adresse et le secret dans .env. Le secret n'est jamais affiché.
set -euo pipefail

cd "$(dirname "$0")/.."
base="$(sed -n 's/^MCP_SERVER_URL=//p' .env)"
base="${base%/}"
secret="$(sed -n 's/^MCP_BEARER_SECRET=//p' .env)"

health="$(curl -s -m 15 -o /dev/null -w '%{http_code}' "$base/health" || true)"
echo "/health : HTTP $health (attendu : 200)"

request='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'
post() {
  curl -s -m 15 -o /dev/null -w '%{http_code}' -X POST -H 'content-type: application/json' \
    -H 'accept: application/json, text/event-stream' -d "$request" -K - "$base/mcp" || true
}
bad="$(printf 'header = "authorization: Bearer mauvais-secret"\n' | post)"
echo "mauvais secret : HTTP $bad (attendu : 401)"
good="$(printf 'header = "authorization: Bearer %s"\n' "$secret" | post)"
echo "bon secret : HTTP $good (attendu : 200)"

if [ "$health" != "200" ] || [ "$bad" != "401" ] || [ "$good" != "200" ]; then
  echo "Le connecteur ne répond pas comme prévu : voir « En cas de problème » dans LISEZMOI.md." >&2
  exit 1
fi

printf '%s' "$secret" | pbcopy
echo "Secret copié dans le presse-papiers. Adresse du connecteur : $base/mcp"
