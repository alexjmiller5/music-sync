"""Pure observation patches and field evidence, independent of enrichment and gestures."""

import json
import re
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import datetime, timezone

from core.model import Action, Live, LiveItem, Mirror
from core.hub import HubError

DISPLAY_FIELDS = ("title", "artists", "album", "album_year", "duration_ms")


def require_observed_contract(hub) -> frozenset[str]:
    """Checks the observed base-field contract; returns the cataloged songs columns."""
    properties = {
        p["col"]: p
        for p in hub.catalog()["properties"]
        if p.get("tbl") == "songs" and not p.get("deleted_at")
    }
    for col in (*DISPLAY_FIELDS, "spotify_ids", "spotify_playable"):
        if col not in properties or properties[col].get("derived_by") is not None:
            raise HubError(
                f"songs.{col} must exist without a derivation binding; live cutover required"
            )
    return frozenset(properties)


def present(value):
    return value is not None and value != "" and value != []


def observations(live: Live) -> dict[str, list[LiveItem]]:
    grouped = defaultdict(list)
    items = [*live.observations, *live.liked.values()]
    items.extend(it for p in live.playlists.values() for it in p.items or [])
    for it in items:
        if it.isrc and not it.is_local and it.observed:
            grouped[it.isrc].append(it)
    return grouped


def evidence_by_song(mirror: Mirror) -> dict[str, list[dict]]:
    grouped = defaultdict(list)
    for row in mirror.observations:
        grouped[row["to_ref"]].append(row)
    return grouped


def availability(
    evidence: list[dict],
    items: list[LiveItem],
    market: str | None,
) -> dict[str, bool]:
    """Positive replacement evidence is per alias and market, never a legacy row flag."""
    known = {
        r["detail"]["track_id"]: r["detail"]["value"]
        for r in evidence
        if r["detail"]["field"] == "spotify_playable" and r["detail"].get("market") == market
    }
    current = {}
    for it in items:
        if it.track_id and it.playable is not None:
            # Conflicting responses for one alias in this pull are not a safe replacement.
            current[it.track_id] = current.get(it.track_id, True) and it.playable
    return known | current


def original_album(items, first_year=None):
    """Choose only an unambiguous album profile for the same recording identity."""
    titles = {
        re.sub(
            r"(?:\s+-\s+|\s*\()(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\)?$",
            "",
            it.name or "",
            flags=re.I,
        ).casefold()
        for it in items
    }
    if len(titles) != 1 or len({tuple(it.artists) for it in items}) != 1:
        return None
    candidates = [
        it
        for it in items
        if it.album_type == "album"
        and it.album_year
        and not re.search(
            r"\b(remaster(?:ed)?|deluxe|expanded|anniversary|reissue|rerelease)\b",
            (it.album or "") + " " + (it.name or ""),
            re.I,
        )
    ]
    if not candidates:
        return None
    year = min(it.album_year for it in candidates)
    if first_year and first_year < year:
        return None
    earliest = [it for it in candidates if it.album_year == year]
    if len({it.album for it in earliest}) != 1:
        return None
    return min(earliest, key=lambda it: (it.playable is not True, it.track_id or ""))


EDITION = re.compile(
    r"\b(remaster(?:ed)?|deluxe|expanded|anniversary|reissue|rerelease|edition|ultimate"
    r"|complete recordings)\b",
    re.I,
)


def _release_rank(item):
    """0: a regular album, 1: a special edition of one, 2: anything else."""
    if item.album_type != "album" or re.search(r"\bremixes\b", item.album, re.I):
        return 2
    return 1 if EDITION.search(item.album) else 0


def better_release(items, saved):
    """The regular album when Spotify's listings disagree, or None to keep the saved name."""

    def norm(name):
        return re.sub(r"\W", "", name.replace("&", "and")).casefold()

    def base(name):
        return norm(re.sub(r"\s*[(\[][^)\]]*[)\]]\s*$", "", name))

    listed = [it for it in items if it.album and it.album_year]
    if not listed:
        return None
    best = min(listed, key=lambda it: (_release_rank(it), it.album_year, it.track_id or ""))
    if not saved:
        return best
    held = [_release_rank(it) for it in listed if norm(it.album) == norm(saved)]
    if not held and any(
        it.album_type == "album" and base(it.album) == base(saved) for it in listed
    ):
        held = [1 if EDITION.search(saved) else 0]  # an edition of an album listed here
    # Nothing but a real album replaces a name, not even one no listing carries any more.
    return best if _release_rank(best) < min(held, default=2) else None


def replacement(song, items):
    """Only complete, fresh, consistent same-ISRC identities authorize replacement."""

    def title(value):
        return (
            re.sub(
                r"(?:\s+-\s+|\s*\()(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\)?$",
                "",
                value or "",
                flags=re.I,
            )
            .strip()
            .casefold()
        )

    if not song.title or not song.artists or not song.duration_ms:
        return None
    candidates = {
        it.track_id: it
        for it in items
        if it.observed
        and it.playable is True
        and it.isrc == song.id
        and it.track_id
        and it.uri == f"spotify:track:{it.track_id}"
        and title(it.name) == title(song.title)
        and tuple(a.casefold() for a in it.artists) == tuple(a.casefold() for a in song.artists)
        and isinstance(it.duration_ms, int)
        and abs(it.duration_ms - song.duration_ms) <= 2000
    }
    if not candidates:
        return None
    original = original_album(list(candidates.values()), song.first_year)
    if original:
        return original
    for tid in song.spotify_ids:
        if tid in candidates:
            return candidates[tid]
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def observation_actions(
    mirror: Mirror,
    live: Live,
    now: datetime,
    *,
    source_ref: str | None = None,
    market: str | None = None,
    fill_only: bool = False,
) -> list[Action]:
    stamp = now.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    acts = []
    prior = {r["id"]: r for r in mirror.observations}
    by_song = evidence_by_song(mirror)
    for isrc, items in sorted(observations(live).items()):
        song = mirror.songs.get(isrc)
        existing = asdict(song) if song else {}
        profiles = [r for r in by_song[isrc] if r["detail"]["field"] in DISPLAY_FIELDS]
        previous = max(
            profiles,
            key=lambda r: (r["detail"]["observed_at"], r["detail"]["field"] == "title", r["id"]),
            default=None,
        )
        representative = previous["detail"]["track_id"] if previous else None
        chosen = min(
            items,
            key=lambda it: (
                it.track_id != representative if representative else True,
                it.playable is not True,
                it.track_id or "",
                json.dumps(asdict(it), sort_keys=True),
            ),
        )
        original = original_album(items, song.first_year if song else None)
        chosen = original or chosen
        observed = {
            "title": chosen.name,
            "artists": chosen.artists,
            "album": chosen.album,
            "album_year": chosen.album_year,
            "duration_ms": chosen.duration_ms,
        }
        # One recording is listed on several releases. Where the listings disagree the
        # saved value stays, except that a regular album replaces a lesser release.
        conflicts = set()
        attributes = {
            "title": "name",
            "artists": "artists",
            "album": "album",
            "album_year": "album_year",
            "duration_ms": "duration_ms",
        }
        for field, attribute in attributes.items():
            values = {
                json.dumps(getattr(item, attribute), sort_keys=True)
                for item in items
                if present(getattr(item, attribute))
            }
            if field == "duration_ms":
                durations = [it.duration_ms for it in items if isinstance(it.duration_ms, int)]
                if (
                    durations
                    and max(durations) - min(durations) <= 2000
                    and all(it.name and it.artists for it in items)
                    and len({it.name.casefold() for it in items}) == 1
                    and len({tuple(a.casefold() for a in it.artists) for it in items}) == 1
                ):
                    continue
            if original and field in ("album", "album_year", "title"):
                continue
            if len(values) > 1:
                conflicts.add(field)
        if conflicts & {"album", "album_year"}:
            conflicts.update({"album", "album_year"})
        release = chosen
        if "album" in conflicts:
            release = better_release(items, existing.get("album"))
            if release:
                conflicts -= {"album", "album_year"}
                observed.update(album=release.album, album_year=release.album_year)
            else:
                release = chosen
        for field in conflicts:
            if present(existing.get(field)):
                observed.pop(field, None)
        # Keep an initial partial release, but never mix it with a later observation.
        has_album = present(existing.get("album")) or present(existing.get("album_year"))
        if has_album and (
            fill_only or not (present(release.album) and present(release.album_year))
        ):
            observed.pop("album", None)
            observed.pop("album_year", None)
        patch = {
            key: value
            for key, value in observed.items()
            if present(value)
            and value != existing.get(key)
            and (not fill_only or not present(existing.get(key)))
        }
        old_ids = existing.get("spotify_ids", [])
        alias_sources = {}
        for it in sorted(items, key=lambda it: (it.track_id or "", it.linked_from_id or "")):
            for alias in (it.track_id, it.linked_from_id):
                if alias:
                    alias_sources.setdefault(alias, it.track_id)
        ids = list(dict.fromkeys([*old_ids, *sorted(alias_sources)]))
        if ids != old_ids:
            patch["spotify_ids"] = ids
        available = availability(by_song[isrc], items, market)
        playable = (
            1
            if any(available.values())
            else 0
            if ids and all(available.get(tid) is False for tid in ids)
            else None
        )
        if (
            playable is not None
            and playable != existing.get("spotify_playable")
            and (not fill_only or existing.get("spotify_playable") is None)
        ):
            patch["spotify_playable"] = playable
        if patch:
            acts.append(Action("upsert_song", isrc=isrc, row={"id": isrc, **patch}))
        if not source_ref:
            continue

        def evidence(field, value, track_id, suffix=""):
            row = {
                "id": f"spotify-observation:{isrc}:{field}{suffix}",
                "from_kind": "takeout",
                "from_ref": source_ref,
                "to_kind": "songs",
                "to_ref": isrc,
                "rel": "evidence_of",
                "asserted_by": "music-sync",
                "detail": {
                    "observed_at": stamp,
                    "kind": "spotify_observation",
                    "field": field,
                    "value": value,
                    "track_id": track_id,
                    "market": market,
                },
            }
            if field in ("album", "album_year") and release.release_date_precision:
                row["detail"].update(
                    release_date=release.release_date,
                    release_date_precision=release.release_date_precision,
                )
            old = prior.get(row["id"])
            # The archive that first observed the current value stays its evidence;
            # re-pointing every run would rewrite tens of thousands of rows hourly.
            unchanged = old is not None and all(
                (old.get("detail") or {}).get(k) == row["detail"].get(k)
                for k in (
                    "field",
                    "value",
                    "track_id",
                    "market",
                    "release_date",
                    "release_date_precision",
                )
            )
            if (fill_only and old) or unchanged:
                return
            acts.append(Action("edge", isrc=isrc, row=row))

        for field, value in observed.items():
            if present(value) and (not fill_only or field in patch):
                source = release if field in ("album", "album_year") else chosen
                evidence(field, value, source.track_id)
        for alias, track_id in sorted(alias_sources.items()):
            if not fill_only or alias not in old_ids:
                evidence("spotify_ids", alias, track_id, f":{alias}")
        current = availability([], items, market)
        for track_id, value in sorted(current.items()):
            evidence("spotify_playable", value, track_id, f":{market or ''}:{track_id}")
    return acts


def merge_actions(actions: list[Action], observed: list[Action]) -> list[Action]:
    """Fold metadata into the first write, preserving later gesture patches and input rows."""
    result = [replace(a, row=dict(a.row) if a.row is not None else None) for a in actions]
    first = {}
    for a in result:
        if a.kind == "upsert_song":
            first.setdefault(a.isrc, a)
    for a in observed:
        if a.kind == "upsert_song" and a.isrc in first:
            first[a.isrc].row.update(a.row)
        else:
            result.append(a)
    return result
