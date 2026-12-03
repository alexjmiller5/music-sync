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


def problem(pair, playlist, observed, holds):
    if (
        playlist is None
        or playlist.items is None
        or any(not item.isrc or not item.observed for item in playlist.items)
    ):
        return "complete current playlist items are required"
    if any(pid == pair.playlist_id for pid, _ in holds) or any(
        item.playable is False for item in playlist.items
    ):
        return "playlist has an availability hold"
    preferred_uri = f"spotify:track:{pair.preferred_track_id}"
    for isrc, uri in ((pair.recognized_isrc, None), (pair.preferred_isrc, preferred_uri)):
        local = [item for item in playlist.items if item.isrc == isrc]
        if len(local) > 1 or (local and uri and local[0].uri != uri):
            return "playlist contains an unexpected or duplicate recording alias"
        uri = local[0].uri if local else uri
        checked = {}
        for item in observed.get(isrc, ()):
            if item.uri and (uri is None or item.uri == uri) and item.playable is not None:
                checked[item.uri] = checked.get(item.uri, True) and item.playable
        if not any(checked.values()):
            return "both recordings need current market availability"
    return None
