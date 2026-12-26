# Canonical secrets manifest - 1Password secret references only, SAFE to commit.
# Refs are BY NAME on purpose: op-project-bootstrap parses this file.
# Local dev:       op run --env-file=.env.tpl -- <cmd>   (see justfile)
# Push to Modal:   just sync-secrets
SPOTIFY_CLIENT_ID=op://Music Sync/Music Sync ENV/SPOTIFY_CLIENT_ID
SPOTIFY_CLIENT_SECRET=op://Music Sync/Music Sync ENV/SPOTIFY_CLIENT_SECRET
SPOTIFY_REFRESH_TOKEN=op://Music Sync/Music Sync ENV/SPOTIFY_REFRESH_TOKEN
# The owner's signed-in web player cookies (core/web_client.py); they last about a year.
SPOTIFY_SP_DC=op://Music Sync/Music Sync ENV/SPOTIFY_SP_DC
SPOTIFY_SP_T=op://Music Sync/Music Sync ENV/SPOTIFY_SP_T
SOMA_HUB_URL=op://Music Sync/Music Sync ENV/SOMA_HUB_URL
SOMA_HUB_TOKEN=op://Music Sync/Music Sync ENV/SOMA_HUB_TOKEN
R2_ACCOUNT_ID=op://Music Sync/Music Sync ENV/R2_ACCOUNT_ID
R2_BUCKET=op://Music Sync/Music Sync ENV/R2_BUCKET
R2_API_TOKEN=op://Music Sync/Music Sync ENV/R2_API_TOKEN
R2_ACCESS_KEY_ID=op://Music Sync/Music Sync ENV/R2_ACCESS_KEY_ID
RECONCILE_ENABLED=op://Music Sync/Music Sync ENV/RECONCILE_ENABLED
# Fernet key that encrypts workspace secrets at rest (core/workspaces.py).
WORKSPACE_SECRET_KEY=op://Music Sync/Music Sync ENV/WORKSPACE_SECRET_KEY
# The Soma tasks binding for "Reconcile capture" tasks: no project relation, since a
# capture is not Music Sync project work (flags keep their own staged binding).
CAPTURE_TASK_CONFIG=op://Music Sync/Music Sync ENV/CAPTURE_TASK_CONFIG
# Healthchecks.io ping URL per check (core/alerts.py), as JSON; `scripts/healthchecks.py` prints it.
HEALTHCHECKS=op://Music Sync/Music Sync ENV/HEALTHCHECKS
