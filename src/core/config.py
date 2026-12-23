"""Settings from env vars - Modal Secret in the cloud, `op run` locally.

One field per line in .env.tpl. Instantiate Settings() inside functions,
never at import time, so tests run without secrets.
"""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator
from pydantic_settings import BaseSettings

from core.model import ISRC_RE


class PlaybackPreference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    playlist_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]+$")]
    recognized_isrc: Annotated[str, StringConstraints(pattern=ISRC_RE)]
    preferred_isrc: Annotated[str, StringConstraints(pattern=ISRC_RE)]
    preferred_track_id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]+$")]


def validate_playback_preferences(values):
    tracks = set()
    for pair in values:
        keys = {(pair.playlist_id, pair.recognized_isrc), (pair.playlist_id, pair.preferred_isrc)}
        if len(keys) != 2 or keys & tracks:
            raise ValueError("playback preferences must be one-to-one within each playlist")
        tracks.update(keys)
    return values


def auto_like_since(value: str | None) -> str | None:
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("Shazam auto-like activation must include a timezone")
    return moment.isoformat()


class Settings(BaseSettings):
    spotify_client_id: str
    spotify_client_secret: str
    spotify_refresh_token: str
    # A second developer app on its own Spotify account, authorized for the same library.
    # Its limits are separate, so work moves to whichever app is open. Empty = one app.
    spotify_client_id_2: str = ""
    spotify_client_secret_2: str = ""
    spotify_refresh_token_2: str = ""
    # Which app these settings act as ("" or "2"); set by second_app, never by env.
    spotify_app: str = ""
    spotify_market: str = "US"
    soma_hub_url: str
    soma_hub_token: str
    r2_account_id: str
    r2_bucket: str
    r2_api_token: str
    r2_access_key_id: str
    # Fernet key that encrypts workspace secrets at rest (core/workspaces.py).
    workspace_secret_key: str = ""
    inbox_cap: int = 100
    # Background reads stop here for the UTC day, leaving the rest of the unpublished
    # Spotify quota to Shazams and likes.
    # shortcut: a guess above one full library read, tune it from music-sync/spotify-usage/.
    sync_daily_requests: int = 1000
    undo_days: int = 7
    # Which workspace these settings act for (core/workspaces.py); set by
    # workspaces.settings_for, never by env.
    workspace: str = "default"
    quick_likes_enabled: bool = False
    shazam_auto_like_since: str | None = None
    playback_preferences: tuple[PlaybackPreference, ...] = ()
    flags_task_config: dict | None = None
    # Soma task binding for "Reconcile capture" tasks; falls back to flags_task_config.
    capture_task_config: dict | None = None

    def second_app(self) -> "Settings | None":
        """These settings as the second app. Its grant opens the default library only."""
        found = (
            self.spotify_client_id_2,
            self.spotify_client_secret_2,
            self.spotify_refresh_token_2,
        )
        if self.spotify_app or self.workspace != "default" or not all(found):
            return None
        return self.model_copy(
            update={
                "spotify_app": "2",
                "spotify_client_id": found[0],
                "spotify_client_secret": found[1],
                "spotify_refresh_token": found[2],
            }
        )

    @field_validator("shazam_auto_like_since")
    @classmethod
    def validate_auto_like_since(cls, value):
        return auto_like_since(value)

    @field_validator("playback_preferences")
    @classmethod
    def validate_preferences(cls, values):
        return validate_playback_preferences(values)
