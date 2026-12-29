# Connecteur Plex sur le NAS Synology

Même installation que le connecteur MPG : DSM 7.2 avec Container Manager, accès SSH en
admin, et HTTPS par le reverse proxy de DSM. Les deux connecteurs peuvent tourner ensemble.

## 1. Remplir `.env`

```sh
cp .env.example .env
open -e .env
```

- `PLEX_URL` : si Plex tourne sur le NAS, mets l'adresse IP du NAS, pas `localhost`.
- `PLEX_TOKEN` : dans Plex Web, ouvre un film, puis « … » > « Obtenir des infos » >
  « Voir le XML ». Le jeton est à la fin de l'adresse, après `X-Plex-Token=`.
- `MCP_SERVER_URL` : l'adresse publique, par exemple `https://plex.tondomaine`.
- `MCP_BEARER_SECRET` : laisse vide, le script le génère.

## 2. Installer

```sh
deploy/deploy-nas.sh ton_admin@adresse_du_nas
```

Le script copie les fichiers dans `/volume1/docker/plex-mcp`, construit l'image, démarre le
conteneur, puis vérifie le serveur et la connexion à Plex. Relance-le pour mettre à jour.

**À la main :** remplis aussi `MCP_BEARER_SECRET` (`openssl rand -hex 32`), copie ce dossier
dans `/volume1/docker/plex-mcp`, puis dans Container Manager : **Projet** > **Créer**.

## 3. HTTPS avec le reverse proxy de DSM

1. **Certificat** : Panneau de configuration > Sécurité > Certificat. Ajoute
   `plex.tondomaine`, qui doit pointer vers ton adresse publique.
2. **Reverse proxy** : Portail de connexion > Avancé > Proxy inversé > Créer.
   Source `HTTPS`, `plex.tondomaine`, port `443`. Destination `HTTP`, `localhost`, port `8788`.
   Si le connecteur MPG utilise un autre port source que 443, prends le même.
3. Associe le certificat à cette entrée (Certificat > Paramètres).
4. Teste et copie le secret : `deploy/connector-url.sh`

La redirection du port 443 de la box, déjà faite pour MPG, sert aussi ici.

## 4. Ajouter le connecteur dans Claude

Dans claude.ai, **Paramètres** > **Connecteurs** > connecteur personnalisé :

- URL : `https://plex.tondomaine/mcp`
- Méthode de connexion : **API key**, avec le secret copié
- Envoi : **Authorization: Bearer**

Laisse les outils qui modifient ou suppriment sur « demander ».

Avec Claude Code :

```sh
claude mcp add --transport http plex https://plex.tondomaine/mcp --header "Authorization: Bearer <MCP_BEARER_SECRET>"
```

## Lecture seule

Par défaut, Claude peut seulement consulter Plex : les outils qui modifient, lancent une
lecture ou suppriment sont masqués et refusés. Pour tout autoriser, mets
`MCP_READ_ONLY=false` dans `.env`, relance `deploy-nas.sh`, puis reconnecte le connecteur
dans Claude pour qu'il voie les nouveaux outils.

## Sécurité

- Le secret donne accès au connecteur, et aussi **aux suppressions** si tu désactives la
  lecture seule : traite-le comme un mot de passe. S'il fuite, vide `MCP_BEARER_SECRET` dans `.env`, relance
  `deploy-nas.sh`, puis mets le nouveau dans Claude.
- Avant de désactiver la lecture seule, interdis la suppression de médias dans Plex
  (Réglages > Bibliothèque) si tu ne veux pas que Claude puisse effacer des fichiers.
- Ne partage pas ce dossier une fois `.env` rempli.

## En cas de problème

Journaux : `sudo docker logs plex-mcp`

| Symptôme | Cause probable |
|---|---|
| 421 « Invalid Host header » | `MCP_SERVER_URL` diffère de l'adresse utilisée par le client |
| 401 avec le bon secret | Le `.env` du Mac et celui du NAS diffèrent : relance `deploy-nas.sh` |
| « Failed to connect to Plex » | `PLEX_URL` ou `PLEX_TOKEN` incorrect, ou pare-feu de DSM qui bloque Docker |
| Un outil de modification manque | Lecture seule active : voir plus haut |
| 502 ou 504 | Conteneur arrêté, ou portail Web Station sur le même port |
| L'ajout échoue dans claude.ai | L'adresse publique doit être sur le port 443 |
