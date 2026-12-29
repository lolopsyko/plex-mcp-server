#!/usr/bin/env bash
# Déploie le connecteur Plex sur le NAS Synology depuis ce Mac, par SSH.
#
#   deploy/deploy-nas.sh admin@192.168.1.10
#
# Variables facultatives : SSH_PORT (22), REMOTE_DIR (/volume1/docker/plex-mcp).
# Le mot de passe sudo du NAS sera demandé. Aucun secret n'est affiché.
set -euo pipefail

HOST="${1:-}"
if [ -z "$HOST" ]; then
  echo "Usage : $0 utilisateur@nas" >&2
  exit 1
fi
REMOTE_DIR="${REMOTE_DIR:-/volume1/docker/plex-mcp}"
SSH_PORT="${SSH_PORT:-22}"
cd "$(dirname "$0")/.."

# ---- contrôles locaux
if [ ! -f .env ]; then
  echo "Fichier .env introuvable : crée-le avec « cp .env.example .env », puis remplis-le." >&2
  exit 1
fi
chmod 600 .env
if grep -Eq '^(PLEX_URL=(http://ADRESSE|$)|PLEX_TOKEN=(remplace_moi|$)|MCP_SERVER_URL=(https://plex\.tondomaine|$))' .env; then
  echo "PLEX_URL, PLEX_TOKEN ou MCP_SERVER_URL n'est pas rempli dans .env." >&2
  exit 1
fi
secret="$(sed -n 's/^MCP_BEARER_SECRET=//p' .env)"
if [ -z "$secret" ]; then
  secret="$(openssl rand -hex 32)"
  tmp="$(mktemp .env.XXXXXX)"
  { grep -v '^MCP_BEARER_SECRET=' .env; printf 'MCP_BEARER_SECRET=%s\n' "$secret"; } > "$tmp"
  mv "$tmp" .env
  echo "==> Secret généré et enregistré dans .env"
fi
if [ "${#secret}" -lt 32 ]; then
  echo "MCP_BEARER_SECRET est trop court dans .env (openssl rand -hex 32)." >&2
  exit 1
fi

# ---- copie des fichiers
echo "==> Copie des fichiers vers $HOST:$REMOTE_DIR"
COPYFILE_DISABLE=1 tar czf - Dockerfile docker-compose.yml .dockerignore .env.example pyproject.toml requirements.txt README.md LICENSE plex_mcp_server.py watcher.py modules |
  ssh -p "$SSH_PORT" "$HOST" "mkdir -p '$REMOTE_DIR' && tar xzf - -C '$REMOTE_DIR'"
ssh -p "$SSH_PORT" "$HOST" "umask 077 && cat > '$REMOTE_DIR/.env' && chmod 600 '$REMOTE_DIR/.env'" < .env

# ---- construction et démarrage (sudo demande un terminal, d'où ssh -t)
echo "==> Construction de l'image et démarrage (plusieurs minutes la première fois)"
ssh -t -p "$SSH_PORT" "$HOST" "
  set -e
  cd '$REMOTE_DIR'
  D=/usr/local/bin/docker
  if sudo \$D compose version >/dev/null 2>&1; then C=\"sudo \$D compose\"; else C='sudo /usr/local/bin/docker-compose'; fi
  \$C up -d --build
  echo '==> Vérification du serveur'
  n=0
  until curl -fsS http://127.0.0.1:8788/health; do
    n=\$((n + 1))
    if [ \$n -ge 15 ]; then echo 'Le serveur ne répond pas : sudo docker logs plex-mcp'; exit 1; fi
    sleep 2
  done
  echo
  echo '==> Vérification de la connexion à Plex'
  R=\$(\$C exec -T plex-mcp python -I -c 'import modules; print(\"Connexion Plex OK :\", modules.connect_to_plex().friendlyName)' 2>&1 | tail -1)
  echo \"\$R\"
  case \"\$R\" in *'Plex OK'*) ;; *) echo 'Vérifie PLEX_URL et PLEX_TOKEN dans .env, puis relance.'; exit 1;; esac
"

echo "==> Terminé. Il reste à configurer le HTTPS : voir l'étape 3 de LISEZMOI.md."
