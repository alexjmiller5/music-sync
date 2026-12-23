"""Workspaces: whose Spotify and Soma a capture or reconcile uses.

`default` is the operator's own and is configured entirely by env
(`Settings()`), exactly as before workspaces existed. Any other workspace is a
record in the app's own R2 state (one registry object) that overrides the
per-user Settings fields: its Spotify refresh token (from Connect Spotify,
core/spotify_connect.py), its Soma hub and task bindings, and its limits.
Secret fields are encrypted at rest with WORKSPACE_SECRET_KEY. The app’s
Spotify developer app and R2 bucket are app infrastructure every
workspace shares. Adding a person = one record + a Connect Spotify link
+ capture clients bound to it; no user database, no code change.
"""

import gzip
import json
import os
import re

from cryptography.fernet import Fernet
from pydantic import TypeAdapter

from core import archive
from core.config import Settings, PlaybackPreference, auto_like_since, validate_playback_preferences

REGISTRY_KEY = "music-sync/workspaces.json.gz"
DEFAULT = "default"
PLAYBACK = TypeAdapter(tuple[PlaybackPreference, ...])


def _task_binding(value):
    parsed = json.loads(value) if isinstance(value, str) else value
    if parsed is not None and not isinstance(parsed, dict):
        raise ValueError("flags_task_config must be a JSON object or null")
    return parsed


def _playback_preferences(value):
    return validate_playback_preferences(
        PLAYBACK.validate_json(value) if isinstance(value, str) else PLAYBACK.validate_python(value)
    )


USER_FIELDS = {
    "shazam_auto_like_since": auto_like_since,
    "quick_likes_enabled": lambda v: str(v).lower() in {"1", "true", "yes"},
    "spotify_refresh_token": str,
    "spotify_market": str,
    "soma_hub_url": str,
    "soma_hub_token": str,
    "inbox_cap": int,
    "undo_days": int,
    "flags_task_config": _task_binding,
    "capture_task_config": _task_binding,
    "playback_preferences": _playback_preferences,
}
SECRET_FIELDS = {"spotify_refresh_token", "soma_hub_token"}
# Not a Settings field: the default workspace keeps the RECONCILE_ENABLED env gate.
FLAGS = {"reconcile_enabled": lambda v: str(v).lower() in {"1", "true", "yes"}}
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class InvalidWorkspace(ValueError):
    pass


class UnknownWorkspace(KeyError):
    pass


ENCRYPTED = "fernet:"


def _cipher(settings: Settings) -> Fernet | None:
    return Fernet(settings.workspace_secret_key) if settings.workspace_secret_key else None


def _registry(settings: Settings) -> dict:
    data = archive.get(settings, REGISTRY_KEY)
    registry = json.loads(gzip.decompress(data)) if data else {}
    for record in registry.values():
        for field in SECRET_FIELDS & record.keys():
            value = record[field]
            if isinstance(value, str) and value.startswith(ENCRYPTED):
                cipher = _cipher(settings)
                if cipher is None:
                    raise InvalidWorkspace(
                        "WORKSPACE_SECRET_KEY is required to read workspace secrets"
                    )
                record[field] = cipher.decrypt(value[len(ENCRYPTED) :].encode()).decode()
    return registry


def _write(settings: Settings, registry: dict) -> None:
    """Secret fields are encrypted at rest; a legacy plaintext value is
    re-encrypted by any save, since the whole registry is rewritten."""
    cipher = _cipher(settings)
    stored = {}
    for workspace, record in registry.items():
        stored[workspace] = dict(record)
        for field in SECRET_FIELDS & record.keys():
            if not record[field]:
                continue
            if cipher is None:
                raise InvalidWorkspace(
                    "WORKSPACE_SECRET_KEY is required to store workspace secrets"
                )
            stored[workspace][field] = ENCRYPTED + cipher.encrypt(record[field].encode()).decode()
    archive.put(settings, REGISTRY_KEY, gzip.compress(json.dumps(stored, sort_keys=True).encode()))


def save(settings: Settings, workspace: str, **fields) -> None:
    """Create or update a workspace record; given fields replace, others are kept.
    A `default` record overrides env field by field (e.g. a Spotify token
    re-granted through Connect Spotify)."""
    if not ID.fullmatch(workspace or ""):
        raise InvalidWorkspace(f"workspace id {workspace!r}: lowercase letters, digits, dashes")
    allowed = {**USER_FIELDS, **FLAGS}
    if bad := sorted(set(fields) - set(allowed)):
        raise InvalidWorkspace(f"not workspace fields: {bad}; allowed {sorted(allowed)}")
    if "playback_preferences" in fields:
        current = settings.model_copy(update={"workspace": workspace})
        pending = archive.get(current, archive.pending_key(current))
        if pending and json.loads(gzip.decompress(pending)) is not None:
            raise InvalidWorkspace("playback preferences cannot change during pending recovery")
    registry = _registry(settings)
    record = registry.get(workspace, {})
    update = {k: allowed[k](v) for k, v in fields.items()}
    if "playback_preferences" in update:
        update["playback_preferences"] = PLAYBACK.dump_python(
            update["playback_preferences"], mode="json"
        )
    record.update(update)
    registry[workspace] = record
    _write(settings, registry)


def remove(settings: Settings, workspace: str) -> bool:
    registry = _registry(settings)
    if workspace == DEFAULT or workspace not in registry:
        return False
    del registry[workspace]
    _write(settings, registry)
    return True


def settings_for(base: Settings, workspace: str) -> Settings:
    record = _registry(base).get(workspace)
    if record is None and workspace != DEFAULT:
        raise UnknownWorkspace(workspace)
    update = {k: v for k, v in (record or {}).items() if k in USER_FIELDS}
    if "playback_preferences" in update:
        update["playback_preferences"] = _playback_preferences(update["playback_preferences"])
    if workspace != DEFAULT:  # the web player cookies are the owner's own login
        update |= {"spotify_sp_dc": "", "spotify_sp_t": ""}
    return base.model_copy(update={**update, "workspace": workspace})


def reconcile_enabled(settings: Settings) -> bool:
    """RECONCILE_ENABLED=1 is the app-wide switch; a non-default workspace
    also needs its own reconcile_enabled flag."""
    if os.environ.get("RECONCILE_ENABLED") != "1":
        return False
    if settings.workspace == DEFAULT:
        return True
    return _registry(settings).get(settings.workspace, {}).get("reconcile_enabled") is True


def ids(settings: Settings) -> list[str]:
    return [DEFAULT, *sorted(set(_registry(settings)) - {DEFAULT})]


def summary(settings: Settings, workspace: str) -> dict:
    registry = _registry(settings)
    if workspace not in registry:
        raise UnknownWorkspace(workspace)
    # Retain legacy registry entries on disk without exposing them to callers.
    record = {
        key: value
        for key, value in registry[workspace].items()
        if key in USER_FIELDS or key in FLAGS
    }
    return {
        "workspace": workspace,
        "set": sorted(record),
        **{k: v for k, v in record.items() if k not in SECRET_FIELDS},
    }
