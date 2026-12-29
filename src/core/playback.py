"""User-approved playback projections for otherwise independent recordings."""

REASON = "approved playback preference"


def physical_references(rule, playlist_id, names):
    return (
        playlist_id in rule.get("in_playlist_ids_any", ())
        or playlist_id in rule.get("not_in_playlist_ids", ())
        or playlist_id in rule.get("genre_any", {}).get("playlist_ids", ())
        or any(
            name in names
            for key in ("in_playlist_any", "not_in_playlist")
            for name in rule.get(key, ())
        )
    )


def _available(pair, observed):
    """Whether Spotify plays the preferred listing now: True, False or None (not known)."""
    uri = f"spotify:track:{pair.preferred_track_id}"
    seen = [
        item.playable
        for item in observed.get(pair.preferred_isrc, ())
        if item.uri == uri and item.playable is not None
    ]
    return all(seen) if seen else None


def unplayable(pair, observed):
    return _available(pair, observed) is False


def problem(pair, playlist, observed):
    if (
        playlist is None
        or playlist.items is None
        or any(not item.isrc or not item.observed for item in playlist.items)
    ):
        return "complete current playlist items are required"
    preferred_uri = f"spotify:track:{pair.preferred_track_id}"
    for isrc, uri in ((pair.recognized_isrc, None), (pair.preferred_isrc, preferred_uri)):
        local = [item for item in playlist.items if item.isrc == isrc]
        if len(local) > 1 or (local and uri and local[0].uri != uri):
            return "playlist contains an unexpected or duplicate recording alias"
    if not _available(pair, observed):
        return "the preferred recording needs current market availability"
    return None
