#!/usr/bin/env bash
# Recopie le code du dépôt et les fichiers de nas/ dans plex-mcp-nas, à côté du dépôt,
# puis refait plex-mcp-nas.zip. Ne touche pas à .env et ne l'inclut jamais dans le zip.
set -euo pipefail
src="$(cd "$(dirname "$0")/.." && pwd)"
cd "$src/.."
dst=plex-mcp-nas

mkdir -p "$dst/modules" "$dst/deploy"
rm -f "$dst"/modules/*.py  # pour ne pas garder un module supprimé du dépôt
cp "$src"/modules/*.py "$dst/modules/"
for f in Dockerfile .dockerignore pyproject.toml requirements.txt README.md LICENSE plex_mcp_server.py watcher.py; do
  cp "$src/$f" "$dst/$f"
done
cp "$src"/nas/{LISEZMOI.md,docker-compose.yml,.env.example} "$dst/"
cp "$src"/nas/deploy/*.sh "$dst/deploy/"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
zip -qrX "$tmp/paquet.zip" "$dst" -x '*/.env' '*/.DS_Store' '*/__pycache__/*'
mv "$tmp/paquet.zip" plex-mcp-nas.zip
echo "Paquet à jour : version $(sed -n 's/^version = "\(.*\)"/\1/p' "$dst/pyproject.toml")"
echo "Pour l'installer : $dst/deploy/deploy-nas.sh ton_admin@adresse_du_nas"
