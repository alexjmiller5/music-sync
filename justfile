set shell := ["bash", "-cu"]

default:
    @just --list

# Dev: live-reloading deploy of app.py against real Modal infra
dev:
    modal serve app.py

test:
    uv run pytest

# All static analysis (read-only, CI-safe)
check:
    uv run ruff check . && uv run ruff format --check .

fmt:
    uv run ruff format . && uv run ruff check --fix .

# Stream logs from the deployed app
logs:
    modal app logs music-sync

# Push .env.tpl secrets into the Modal secret store (no plaintext touches disk;
# the modal CLI rejects process-substitution FIFOs, hence the stdin script).
# The SDK uses the caller's Modal environment or native Modal profile.
sync-secrets:
    op inject -i .env.tpl | uv run scripts/sync_secrets.py music-sync

deploy: test sync-secrets
    modal deploy app.py

# --- project-specific recipes below (one-offs live in scripts/, run directly) ---

# Consumer-app capture tokens: `just clients issue "<device>" [workspace]`
# prints an enrollment link for Offline Shazam; `just clients revoke <client_id>`.
clients action arg="" ws="":
    uv run scripts/capture_clients.py {{action}} {{quote(arg)}} {{ws}}

# Album versions: `scan` looks up the liked songs that are not on an album, `report` prints
# what it proposes, `pick <isrc> <track id|keep>` answers one, `picks <file.json>` many
[positional-arguments]
versions action *args:
    uv run scripts/versions.py "$@"

# Workspaces (another person's Spotify and Soma): `list`, `show <id>`,
# `set <id>` (KEY=VALUE on stdin), `connect-link <id>` (Connect Spotify invite)
[positional-arguments]
workspace action *args:
    uv run scripts/workspace.py "$@"

# Playlist kinds, smart rules and covers: `list`, `create "<name>" '<rule json>'`,
# `smart <id> '<rule json>'`, `curated <id>`, `clear <id>`, `cover <id> <image.jpg>`,
# `import-covers [--apply]` (scripts/rules.py)
[positional-arguments]
rules action *args:
    uv run scripts/rules.py "$@"
