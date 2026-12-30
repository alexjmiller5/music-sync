"""Plain dataclasses shared by mirror, reconcile, actions."""

from dataclasses import dataclass, field

ISRC_RE = r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$"


@dataclass
class Song:
    id: str
    liked: int
    liked_at: str | None
    first_seen: str
    spotify_ids: list[str] = field(default_factory=list)
    spotify_playable: int | None = None
    first_year: int | None = None
    deezer_genres: list[str] = field(default_factory=list)
    mb_tags: list[str] = field(default_factory=list)
    title: str | None = None
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    album_year: int | None = None
    duration_ms: int | None = None
    shazam_last_at: str | None = None
    # When you found it yourself (an agent's row, or a hand-add); see core/new_songs.py.
    found_at: str | None = None
    # The Cochlea capture this recording was picked for when Spotify had no exact match.
    resolves_capture: str | None = None
    # When it last left New songs (aged out or removed by hand): it stays out until it
    # comes your way again.
    new_songs_left_at: str | None = None
    # Plays of every version of the song, on one version's row (core/plays.py).
    play_count: int | None = None
    last_played_at: str | None = None
    # Why this copy is the one used; None = not checked for an album version (core/versions.py).
    release_reason: str | None = None
    # Plays from an old iTunes library, imported once; they follow the song (core/versions.py).
    itunes_play_count: int | None = None


@dataclass
class Playlist:
    id: str
    name: str
    kind: str
    rule: dict | None
    description: str | None
    snapshot_id: str | None
    pinned: int
    expires_at: str | None
    # The cover in soma (core/covers.py): retained file key and its hash, and what
    # Music Sync last uploaded ({sha256, spotify_url}).
    cover_file: str | None = None
    cover_sha256: str | None = None
    cover_applied: dict | None = None


@dataclass
class Membership:
    playlist_id: str
    isrc: str
    spotify_track_id: str
    added_at: str
    deleted_at: str | None = None

    @property
    def id(self) -> str:
        return f"{self.playlist_id}:{self.isrc}"


@dataclass
class Capture:
    isrc: str
    from_kind: str


@dataclass
class Mirror:
    songs: dict[str, Song]
    playlists: dict[str, Playlist]
    memberships: dict[tuple[str, str], Membership]
    deleted_memberships: list[Membership]
    captures: set[tuple[str, str]]  # (isrc, from_kind)
    observations: list[dict] = field(default_factory=list)
    revisions: dict[str, dict[str, dict]] = field(default_factory=dict)


@dataclass
class LiveItem:
    isrc: str | None
    track_id: str | None
    uri: str | None
    added_at: str
    playable: bool | None
    is_local: bool
    name: str | None
    artists: list[str]
    album: str | None = None
    album_year: int | None = None
    duration_ms: int | None = None
    linked_from_id: str | None = None
    observed: bool = True  # False: rebuilt from the catalog for a reused smart playlist
    album_type: str | None = None
    release_date: str | None = None
    release_date_precision: str | None = None


@dataclass
class LivePlaylist:
    id: str
    name: str
    description: str | None
    snapshot_id: str | None
    items: list[LiveItem] | None
    image_url: str | None = None  # the cover Spotify shows now (from the playlist listing)


@dataclass
class Live:
    playlists: dict[str, LivePlaylist]
    liked: dict[str, LiveItem]
    raw: dict
    observations: list[LiveItem] = field(default_factory=list)


@dataclass
class Action:
    kind: str
    playlist_id: str | None = None
    isrc: str | None = None
    uri: str | None = None
    text: str | None = None
    row: dict | None = None
    reason: str = ""
    playlist_name: str | None = None
    title: str | None = None
    uris: list[str] | None = None  # arrange_items: the playlist's complete order
    # arrange_items: the order it was planned from (None: read the playlist when applying)
    current: list[str] | None = None
