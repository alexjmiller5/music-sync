"""Pure reconcile: (mirror, live) -> ordered actions. No I/O. Spec section 5.3."""

import dataclasses
import html
from datetime import datetime, timezone

from core import covers, metadata, playback, rules
from core.config import PlaybackPreference
from core.model import Action, Live, LiveItem, Membership, Mirror, Song

ORDER = [
    "like",
    "add_item",
    "remove_item",
    "readd_item",
    "arrange_items",
    "set_description",
    "set_cover",
    "delete_playlist",
    "upsert_song",
    "upsert_playlist",
    "upsert_membership",
    "delete_membership",
    "edge",
    "flag",
]


def preferred_uri(song: Song) -> str | None:
    return f"spotify:track:{song.spotify_ids[0]}" if song.spotify_ids else None


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _earliest(known: str | None, observed: str) -> str:
    if not known:
        return observed
    try:
        return min(known, observed, key=datetime.fromisoformat)
    except ValueError:
        return observed


def _strip_synced(desc: str | None) -> str:
    # Spotify hands a description back HTML-escaped ("/" as "&#x2F;").
    return html.unescape(desc or "").split(" · synced ")[0]


def plan(
    mirror: Mirror,
    live: Live,
    now: datetime,
    inbox_cap: int = 100,
    undo_days: int = 7,
    today: str | None = None,
    observation_only: bool = False,
    *,
    source_ref: str | None = None,
    market: str | None = None,
    curation_likes: set[str] | frozenset[str] = frozenset(),
    playback_preferences: tuple[PlaybackPreference, ...] = (),
) -> list[Action]:
    live = dataclasses.replace(
        live,
        playlists={
            pid: p
            for pid, p in live.playlists.items()
            if not (mirror.playlists.get(pid) and mirror.playlists[pid].kind == "archive")
        },
    )
    if observation_only:
        return observe(mirror, live, now, source_ref=source_ref, market=market)
    # A retained pull includes fresh candidates, so recovery repeats the same decision.
    from core.mirror import item_from_raw

    replacements = {}
    candidates = [
        item_from_raw(row)
        for row in [
            *live.raw.get("replacement_candidates", []),
            *live.raw.get("availability_checks", []),
        ]
    ]
    for isrc, song in mirror.songs.items():
        selected = metadata.replacement(song, candidates)
        if selected:
            replacements[isrc] = selected
    holds = {(pid, isrc) for pid, isrc in live.raw.get("availability_holds", [])}
    # A smart rule's `not_isrcs` is the owner's own exclusion: an unavailable song named
    # there is removed by the rule instead of pausing its playlist.
    excluded = {
        (p.id, isrc.upper())
        for p in mirror.playlists.values()
        if p.kind == "smart"
        for isrc in (p.rule or {}).get("not_isrcs", [])
    }
    holds -= excluded
    replacement_actions = [
        Action(
            "like",
            isrc=isrc,
            uri=replacements[isrc].uri,
            reason="restored Spotify availability; preserved like",
        )
        for isrc in live.raw.get("availability_likes", [])
        if isrc in replacements
    ]
    playlists = {}
    replaced_orders = {}
    for pid, playlist in live.playlists.items():
        start = len(replacement_actions)
        prior_holds = {(q, i) for q, i in holds if q == pid}
        items = None if playlist.items is None else list(playlist.items)
        if items is not None:
            for isrc, selected in replacements.items():
                prior = [it for it in items if it.isrc == isrc]
                missing = (pid, isrc) in holds
                # Duplicate occurrences and unidentified slots require an owner decision.
                if len(prior) > 1 or any(not it.isrc for it in items):
                    continue
                old = prior[0] if prior else None
                if not (
                    missing or (old and old.playable is False and old.track_id != selected.track_id)
                ):
                    continue
                member = mirror.memberships.get((pid, isrc))
                stamp = member.added_at if member else old.added_at
                chosen = dataclasses.replace(selected, added_at=stamp)
                replacement_actions.append(
                    Action(
                        "add_item",
                        playlist_id=pid,
                        isrc=isrc,
                        uri=chosen.uri,
                        reason="verified playable recording alias",
                    )
                )
                if old:
                    replacement_actions.append(
                        Action(
                            "remove_item",
                            playlist_id=pid,
                            isrc=isrc,
                            uri=old.uri,
                            reason="unavailable recording alias",
                        )
                    )
                    items[items.index(old)] = chosen
                else:
                    items.append(chosen)
                holds.discard((pid, isrc))
        blocked = any(q == pid for q, _ in holds) or any(
            (it.playable is False and (pid, (it.isrc or "").upper()) not in excluded) or not it.isrc
            for it in items or []
        )
        if blocked:
            del replacement_actions[start:]
            holds.update(prior_holds)
            items = playlist.items
        elif len(replacement_actions) > start:
            current = [it.uri for it in playlist.items]
            replaced_orders[pid] = current
            replacement_actions.append(
                Action(
                    "arrange_items",
                    playlist_id=pid,
                    uris=[it.uri for it in items],
                    current=current,
                    reason="preserve order while replacing unavailable alias",
                )
            )
        playlists[pid] = dataclasses.replace(playlist, items=items)
    live = dataclasses.replace(
        live,
        playlists=playlists,
        raw={**live.raw, "availability_holds": sorted(holds)},
        observations=[*live.observations, *candidates],
    )
    today = today or now.date().isoformat()
    now_s = _iso(now)
    acts: list[Action] = replacement_actions
    current_names = {p.id: p.name for p in mirror.playlists.values()}
    current_names.update({p.id: p.name for p in live.playlists.values()})
    names = {}
    for pid, name in current_names.items():
        names[name] = None if name in names else pid
    kind_of = {pid: p.kind for pid, p in mirror.playlists.items()}
    inbox_ids = {pid for pid, k in kind_of.items() if k == "inbox"}
    liked_now = set(live.liked)
    liked_before = {s.id for s in mirror.songs.values() if s.liked}
    no_isrc: list[str] = []
    paused = {pid for pid, _ in live.raw.get("availability_holds", [])}
    paused.update(
        p.id
        for p in live.playlists.values()
        if any(
            it.playable is False and (p.id, (it.isrc or "").upper()) not in excluded
            for it in p.items or []
        )
    )
    flags: list[str] = [
        f"{pid}: Spotify availability uncertain or unavailable; catalog membership retained and playlist writes paused"
        for pid in sorted(paused)
    ]
    rule_flags: list[str] = []
    observed = metadata.observations(live)
    evidence = metadata.evidence_by_song(mirror)
    available = {
        isrc: metadata.availability(evidence[isrc], items, market)
        for isrc, items in observed.items()
    }

    # Index earliest observation; decide duplicate repairs after final membership.
    actual = {}
    duplicates = {}
    for lp in live.playlists.values():
        for it in sorted(lp.items or [], key=lambda x: x.added_at):
            if not it.isrc:
                no_isrc.append(f"{lp.name}: {it.name} (no ISRC or local file)")
                continue
            key = (lp.id, it.isrc)
            if key not in actual:
                actual[key] = it
            else:
                duplicates.setdefault(key, []).append(it)

    # Seed complete identity before tombstones, including a conflicting new add/un-heart.
    # Later intended patches merge over this observation in the applicator.
    for (pid, isrc), it in actual.items():
        if (
            pid in mirror.playlists
            and (pid, isrc) not in mirror.memberships
            and (pid, isrc) not in duplicates
        ):
            acts.append(
                Action(
                    "upsert_membership",
                    playlist_id=pid,
                    isrc=isrc,
                    row={
                        "id": f"{pid}:{isrc}",
                        "playlist_id": pid,
                        "song_id": isrc,
                        "spotify_track_id": it.track_id,
                        "added_at": it.added_at,
                        "deleted_at": None,
                    },
                )
            )

    # songs: new rows + liked transitions (rules 1, 2)
    seen_isrcs = liked_now | {isrc for (_, isrc) in actual}
    for isrc in sorted(seen_isrcs):
        li = live.liked.get(isrc)
        liked = 1 if li else 0
        liked_at = li.added_at if li else None
        if liked_at:
            value = datetime.fromisoformat(liked_at)
            if value.tzinfo is None:
                raise ValueError("liked_at: timezone required")
            liked_at = _iso(value.astimezone(timezone.utc))
        s = mirror.songs.get(isrc)
        if s is None:
            row = {"id": isrc, "liked": liked, "liked_at": liked_at, "first_seen": now_s}
            # A song new to the catalog that you added to a curated playlist or New
            # songs yourself was found by you then (New songs orders by it).
            hand = [
                it.added_at
                for (pid, i), it in actual.items()
                if i == isrc and kind_of.get(pid) in ("curated", "inbox") and it.added_at
            ]
            if hand:
                row["found_at"] = _iso(
                    min(datetime.fromisoformat(t) for t in hand).astimezone(timezone.utc)
                )
            acts.append(Action("upsert_song", isrc=isrc, row=row))
            src = next(
                (
                    (pid, it)
                    for (pid, i), it in actual.items()
                    if i == isrc and pid not in inbox_ids
                ),
                None,
            )
            from_kind, from_ref = (
                ("playlist", src[0])
                if src
                else ("like", "liked")
                if li
                else ("playlist", next(pid for (pid, i) in actual if i == isrc))
            )
            acts.append(
                Action(
                    "edge",
                    isrc=isrc,
                    row={
                        "id": f"{from_kind}:{from_ref}:{isrc}",
                        "from_kind": from_kind,
                        "from_ref": from_ref,
                        "to_kind": "songs",
                        "to_ref": isrc,
                        "rel": "imported_from",
                        "asserted_by": "music-sync",
                        "detail": {"created_row": 1},
                    },
                )
            )
        elif (s.liked, s.liked_at) != (liked, liked_at) and isrc not in (liked_before - liked_now):
            acts.append(
                Action(
                    "upsert_song", isrc=isrc, row={"id": isrc, "liked": liked, "liked_at": liked_at}
                )
            )

    # A known song you added to New songs by hand came your way again at that time.
    for (pid, isrc), it in sorted(actual.items()):
        s = mirror.songs.get(isrc)
        if pid in inbox_ids and s and (pid, isrc) not in mirror.memberships and it.added_at:
            found = _iso(datetime.fromisoformat(it.added_at).astimezone(timezone.utc))
            if not s.found_at or datetime.fromisoformat(found) > datetime.fromisoformat(s.found_at):
                acts.append(Action("upsert_song", isrc=isrc, row={"id": isrc, "found_at": found}))

    acts = metadata.merge_actions(
        acts, metadata.observation_actions(mirror, live, now, source_ref=source_ref, market=market)
    )

    # Likes and curated membership are independent. Smart rules alone decide
    # smart membership; a like transition never edits a curated playlist.
    unhearted = liked_before - liked_now
    for isrc in sorted(unhearted):
        acts.append(
            Action("upsert_song", isrc=isrc, row={"id": isrc, "liked": 0, "liked_at": None})
        )

    ambiguous_aliases = {
        isrc
        for isrc, items in observed.items()
        if len({item.track_id for item in items if item.track_id}) > 1
    }
    for isrc in sorted(ambiguous_aliases & set(curation_likes)):
        flags.append(f"{isrc}: multiple observed aliases; auto-like requires review")

    # added to curated while unliked (rule 3): like it. Tie with un-heart: un-heart won above.
    to_like: dict[str, tuple[str, str]] = {}  # isrc -> (uri, curated playlist id)
    for (pid, isrc), it in actual.items():
        if (
            kind_of.get(pid) == "curated"
            and isrc not in liked_now
            and isrc not in unhearted
            and isrc not in ambiguous_aliases
            and not any(i == isrc for _, i in duplicates)
        ):
            if isrc in curation_likes:
                to_like[isrc] = (it.uri, pid)
    for isrc, (uri, pid) in sorted(to_like.items()):
        acts.append(Action("like", isrc=isrc, uri=uri, reason="in curated playlist"))
        acts.append(
            Action("upsert_song", isrc=isrc, row={"id": isrc, "liked": 1, "liked_at": now_s})
        )
        # only for songs that already existed: a brand-new song already got its
        # created_row=1 edge from the new-song branch above (rule 1); a second
        # edge here would merge over it and regress created_row to 0.
        if isrc in mirror.songs and (isrc, "playlist") not in mirror.captures:
            acts.append(
                Action(
                    "edge",
                    isrc=isrc,
                    row={
                        "id": f"playlist:{pid}:{isrc}",
                        "from_kind": "playlist",
                        "from_ref": pid,
                        "to_kind": "songs",
                        "to_ref": isrc,
                        "rel": "imported_from",
                        "asserted_by": "music-sync",
                        "detail": {"created_row": 0},
                    },
                )
            )
    liked_effective = (liked_now | set(to_like)) - unhearted

    view = dataclasses.replace(
        mirror,
        songs={i: dataclasses.replace(s) for i, s in mirror.songs.items()},
        memberships=dict(mirror.memberships),
        captures=set(mirror.captures),
    )
    for a in acts:
        if a.kind == "upsert_song":
            s = view.songs.get(a.isrc) or Song(a.isrc, 0, None, now_s)
            view.songs[a.isrc] = dataclasses.replace(s, **a.row)
        elif a.kind == "upsert_membership":
            row = {k: v for k, v in a.row.items() if k not in ("id", "song_id")}
            view.memberships[(a.playlist_id, a.isrc)] = Membership(isrc=a.isrc, **row)
        elif a.kind == "delete_membership":
            view.memberships.pop((a.playlist_id, a.isrc), None)
        elif a.kind == "edge" and a.row["rel"] == "imported_from":
            view.captures.add((a.isrc, a.row["from_kind"]))

    member_ids = None

    def routing_uri(isrc, fallback=None):
        nonlocal member_ids
        verified = sorted(tid for tid, ok in available.get(isrc, {}).items() if ok)
        live_ids = sorted({it.track_id for it in observed.get(isrc, []) if it.track_id})
        source = metadata.original_album(
            observed.get(isrc, []), view.songs.get(isrc).first_year if isrc in view.songs else None
        )
        if source and available.get(isrc, {}).get(source.track_id) is True:
            return f"spotify:track:{source.track_id}"
        ids = verified or live_ids or ([fallback] if fallback else [])
        if ids:
            return f"spotify:track:{ids[0]}"
        if member_ids is None:
            member_ids = {}
            for m in mirror.memberships.values():
                if m.spotify_track_id:
                    member_ids[m.isrc] = min(
                        member_ids.get(m.isrc, m.spotify_track_id), m.spotify_track_id
                    )
        if isrc in member_ids:
            return f"spotify:track:{member_ids[isrc]}"
        s = view.songs.get(isrc)
        return preferred_uri(s) if s else None

    # Re-liking does not resurrect a removed curated membership. Retained
    # tombstones are evidence, not an instruction to undo a user's removal.

    if len(inbox_ids) > 1:
        flags.append(f"{len(inbox_ids)} inbox playlists are configured; exactly one is expected")
    for pid in sorted(inbox_ids - set(live.playlists)):
        flags.append(f"{pid}: inbox playlist missing from Spotify")

    # New songs (rule 6): the inbox_cap songs that most recently came your way,
    # newest first (core/new_songs.py), reached by one arrange operation.
    # One view decides every ruled playlist (core/rules.py): New songs here, the smart
    # playlists below, including freshly observed songs and gestures.
    for isrc in liked_effective:
        if isrc in view.songs:
            view.songs[isrc].liked = 1
    for isrc in unhearted:
        if isrc in view.songs:
            view.songs[isrc].liked = 0
    in_inbox = {
        it.isrc: it.uri
        for pid in inbox_ids
        if pid in live.playlists
        for it in live.playlists[pid].items or []
        if it.isrc
    }
    rule_errors: dict[str, str] = {}
    ranked = rules.ranked(
        view,
        names,
        rule_errors,
        inbox_cap=inbox_cap,
        routable={isrc for isrc in view.songs if isrc in in_inbox or routing_uri(isrc)},
    )
    for pid in inbox_ids - paused:
        lp = live.playlists.get(pid)
        if not lp or lp.items is None:
            continue
        if any(duplicate_pid == pid for duplicate_pid, _ in duplicates):
            # URI removal affects every matching occurrence, and membership rows
            # cannot choose a surviving occurrence without the owner's review.
            continue
        if any(not it.isrc for it in lp.items):
            flags.append(f"{lp.name}: holds an item without an ISRC; its order is left alone")
            continue
        held = {it.isrc: it for it in lp.items}
        order = ranked.get(pid, [])
        uri_of = {isrc: it.uri for isrc, it in held.items()}
        uri_of.update({isrc: routing_uri(isrc) for isrc in order if isrc not in uri_of})
        for isrc in order:
            if isrc not in held:
                known = mirror.memberships.get((pid, isrc))
                acts.append(
                    Action(
                        "upsert_membership",
                        playlist_id=pid,
                        isrc=isrc,
                        row={
                            "id": f"{pid}:{isrc}",
                            "playlist_id": pid,
                            "song_id": isrc,
                            "spotify_track_id": uri_of[isrc].split(":")[-1],
                            "added_at": _earliest(known.added_at if known else None, now_s),
                            "deleted_at": None,
                        },
                    )
                )
                actual[(pid, isrc)] = LiveItem(
                    isrc, uri_of[isrc].split(":")[-1], uri_of[isrc], now_s, None, False, None, []
                )
        for isrc in sorted(set(held) - set(order)):
            acts.append(
                Action(
                    "delete_membership",
                    playlist_id=pid,
                    isrc=isrc,
                    row={"id": f"{pid}:{isrc}", "deleted_at": now_s},
                )
            )
            actual.pop((pid, isrc), None)
        uris = [uri_of[isrc] for isrc in order]
        if uris != [it.uri for it in lp.items]:
            acts.append(
                Action("arrange_items", playlist_id=pid, uris=uris, reason="new songs order")
            )

    # smart materialization (rule 7)
    desired = {pid: set(songs) for pid, songs in ranked.items() if kind_of.get(pid) == "smart"}
    for pid, msg in rule_errors.items():
        name = mirror.playlists[pid].name if pid in mirror.playlists else pid
        rule_flags.append(f"{name}: rule error: {msg}")
    projected = {}
    for pair in playback_preferences:
        pid = pair.playlist_id
        p = mirror.playlists.get(pid)
        lp = live.playlists.get(pid)
        if (
            not p
            or p.kind != "smart"
            or not isinstance(p.rule, dict)
            or p.rule.keys()
            & {
                "latest_likes",
                "captured_by",
            }
            or not {pair.recognized_isrc, pair.preferred_isrc} <= view.songs.keys()
        ):
            flags.append(
                f"{pid}: playback preference requires two known recordings and a regular smart playlist"
            )
            paused.add(pid)
            continue
        if not {pair.recognized_isrc, pair.preferred_isrc} <= desired.get(pid, set()):
            continue
        playlist_names = {p.name, lp.name} if lp else {p.name}
        if any(
            playback.physical_references(other.rule or {}, pid, playlist_names)
            for other in mirror.playlists.values()
            if other.kind == "smart" and other.id not in rule_errors
        ):
            flags.append(f"{pid}: playback preference paused because a rule reads its membership")
            paused.add(pid)
            continue
        if issue := playback.problem(pair, lp, observed, holds):
            flags.append(f"{pid}: playback preference paused: {issue}")
            paused.add(pid)
            continue
        projected.setdefault(pid, []).append(pair)
    for pid, want in desired.items():
        if pid in paused:
            continue
        lp = live.playlists.get(pid)
        p = mirror.playlists[pid]
        if lp is None or lp.items is None:
            continue
        if p.pinned == 0 and p.expires_at and p.expires_at < now_s:
            continue
        if any(q == pid for q, _ in duplicates):
            continue  # No partial membership changes while keeper decisions are unresolved.
        have = {isrc for (q, isrc) in actual if q == pid}
        preferences = projected.get(pid, ())
        projected_sources = {pair.recognized_isrc: pair for pair in preferences}
        projected_albums = {pair.preferred_isrc: pair for pair in preferences}
        want = want - projected_sources.keys()
        for isrc in sorted(want - have):
            pair = projected_albums.get(isrc)
            uri = f"spotify:track:{pair.preferred_track_id}" if pair else routing_uri(isrc)
            if not uri:
                flags.append(f"{p.name}: {isrc} has no Spotify id yet")
                continue
            acts.append(
                Action(
                    "add_item",
                    playlist_id=pid,
                    isrc=isrc,
                    uri=uri,
                    reason=playback.REASON if pair else "matches rule",
                    row={"pair": pair.model_dump(), "snapshot_id": lp.snapshot_id}
                    if pair
                    else None,
                )
            )
            known = mirror.memberships.get((pid, isrc))
            acts.append(
                Action(
                    "upsert_membership",
                    playlist_id=pid,
                    isrc=isrc,
                    row={
                        "id": f"{pid}:{isrc}",
                        "playlist_id": pid,
                        "song_id": isrc,
                        "spotify_track_id": uri.split(":")[-1],
                        "added_at": _earliest(known.added_at if known else None, now_s),
                        "deleted_at": None,
                    },
                )
            )
            # The planned addition is final membership: upkeep must not tombstone it.
            actual[(pid, isrc)] = LiveItem(
                isrc, uri.split(":")[-1], uri, now_s, None, False, None, []
            )
        for isrc in sorted(have - want):
            pair = projected_sources.get(isrc)
            acts.append(
                Action(
                    "remove_item",
                    playlist_id=pid,
                    isrc=isrc,
                    uri=actual[(pid, isrc)].uri,
                    reason=playback.REASON if pair else "removed by rule",
                    row={"pair": pair.model_dump(), "snapshot_id": lp.snapshot_id}
                    if pair
                    else None,
                )
            )
            acts.append(
                Action(
                    "delete_membership",
                    playlist_id=pid,
                    isrc=isrc,
                    row={"id": f"{pid}:{isrc}", "deleted_at": now_s},
                )
            )
            actual.pop((pid, isrc))
        # Order: latest-like rules use like time; others use came-your-way time. One
        # arrangement from the observed order covers the adds and removes above, placing
        # each new match at its position instead of appending it.
        if any(not it.isrc for it in lp.items):
            flags.append(f"{p.name}: holds an item without an ISRC; its order is left alone")
        else:
            uris = [actual[(pid, isrc)].uri for isrc in ranked[pid] if (pid, isrc) in actual]
            current, kept = [it.uri for it in lp.items], set(uris)
            # Removals alone keep the others' order; any add is placed by the arrangement.
            if uris != [u for u in current if u in kept]:
                acts.append(
                    Action(
                        "arrange_items",
                        playlist_id=pid,
                        uris=uris,
                        current=current,
                        reason="came your way order",
                    )
                )
        text = rules.describe(p.rule, today, {p.id: p.name for p in view.playlists.values()})
        if _strip_synced(text) != _strip_synced(lp.description):
            acts.append(Action("set_description", playlist_id=pid, text=text))

    # Replacing a recording alias requires review, even with positive availability.
    # A playable alternative is evidence for that review, never keeper approval.
    for (pid, isrc), it in actual.items():
        if it.playable is False and pid not in inbox_ids:
            flags.append(f"{pid}: {isrc} unplayable; replacement requires review")

    # ephemeral expiry (rule 10)
    expired_ids: set[str] = set()
    for p in mirror.playlists.values():
        if (
            p.kind == "smart"
            and p.pinned == 0
            and p.expires_at
            and p.expires_at < now_s
            and p.id in live.playlists
        ):
            expired_ids.add(p.id)
            acts.append(Action("delete_playlist", playlist_id=p.id, reason="ephemeral expired"))
            acts.append(
                Action("upsert_playlist", playlist_id=p.id, row={"id": p.id, "deleted_at": now_s})
            )

    # Covers live in soma (core/covers.py); Spotify's current image comes from the listing.
    for pid, p in sorted(mirror.playlists.items()):
        lp = live.playlists.get(pid)
        if lp is None or pid in expired_ids:
            continue
        step = covers.decide(p, lp.image_url)
        if step == "upload":
            row = {"file": p.cover_file, "sha256": p.cover_sha256, "before": lp.image_url}
            acts.append(
                Action(
                    "set_cover",
                    playlist_id=pid,
                    row={**row, "name": p.name},
                    reason="cover changed",
                )
            )
        elif step == "adopt":
            seen = {"sha256": p.cover_sha256, "spotify_url": lp.image_url}
            acts.append(
                Action("upsert_playlist", playlist_id=pid, row={"id": pid, "cover_applied": seen})
            )

    for (pid, isrc), drops in duplicates.items():
        flags.append(
            f"{pid}: {isrc} has {len(drops) + 1} occurrences; keeper and metadata require review"
        )

    # mirror upkeep (rule 11) - skip playlists soft-deleted above: no plain upsert_playlist
    # row (it would overwrite deleted_at) and no membership upserts for a deleted playlist
    for lp in live.playlists.values():
        if lp.id not in mirror.playlists:
            flags.append(f"{lp.id}: playlist classification requires review")
            continue
        if lp.id in expired_ids:
            continue
        row = {
            "id": lp.id,
            "name": lp.name,
            "description": lp.description,
            "snapshot_id": lp.snapshot_id,
            "last_reconciled": now_s,
        }
        if lp.id not in mirror.playlists:
            row.update({"kind": "curated", "pinned": 1})
        if lp.items is not None:
            row["track_count"] = len(lp.items)
        acts.append(Action("upsert_playlist", playlist_id=lp.id, row=row))
        if lp.items is None:
            continue
        for (pid, isrc), it in actual.items():
            if pid != lp.id:
                continue
            m = mirror.memberships.get((pid, isrc))
            if (pid, isrc) not in duplicates and (m is None or m.spotify_track_id != it.track_id):
                acts.append(
                    Action(
                        "upsert_membership",
                        playlist_id=pid,
                        isrc=isrc,
                        row={
                            "id": f"{pid}:{isrc}",
                            "playlist_id": pid,
                            "song_id": isrc,
                            "spotify_track_id": it.track_id,
                            # A replacement alias keeps the recording's earliest add date.
                            "added_at": _earliest(m.added_at if m else None, it.added_at),
                            "deleted_at": None,
                        },
                    )
                )
        gone = {isrc for (pid, isrc) in mirror.memberships if pid == lp.id} - {
            isrc for (pid, isrc) in actual if pid == lp.id
        }
        already = {a.row["id"] for a in acts if a.kind == "delete_membership"}
        for isrc in sorted(gone):
            if lp.id not in paused and f"{lp.id}:{isrc}" not in already:
                acts.append(
                    Action(
                        "delete_membership",
                        playlist_id=lp.id,
                        isrc=isrc,
                        row={"id": f"{lp.id}:{isrc}", "deleted_at": now_s},
                    )
                )

    if no_isrc:
        acts.append(
            Action(
                "flag",
                text="Items without ISRC (skipped): " + "; ".join(sorted(set(no_isrc))),
                reason="no_isrc",
            )
        )
    for f in flags:
        acts.append(Action("flag", text=f, reason="attention"))
    for f in rule_flags:
        acts.append(Action("flag", text=f, reason="rule"))
    for action in acts:
        if action.kind == "arrange_items" and action.playlist_id in replaced_orders:
            action.current = replaced_orders[action.playlist_id]
    rank = {k: i for i, k in enumerate(ORDER)}
    return sorted(
        _left(
            [
                a
                for a in acts
                if not (a.kind == "upsert_membership" and a.playlist_id in expired_ids)
                and not (
                    a.playlist_id in paused
                    and a.kind
                    in {
                        "add_item",
                        "remove_item",
                        "readd_item",
                        "arrange_items",
                        "delete_playlist",
                        "delete_membership",
                    }
                )
            ],
            inbox_ids,
        ),
        key=lambda a: rank[a.kind],
    )


def _left(acts: list[Action], inbox_ids: set[str]) -> list[Action]:
    """A song leaving New songs is a fact about the song (`new_songs_left_at`): it stays
    out until it comes your way again, whether it aged out or was removed by hand."""
    out = list(acts)
    first = {}
    for a in acts:
        if a.kind == "upsert_song":
            first.setdefault(a.isrc, a)
    for a in acts:
        if a.kind == "delete_membership" and a.playlist_id in inbox_ids:
            left = {"new_songs_left_at": a.row["deleted_at"]}
            if a.isrc in first:
                first[a.isrc].row.update(left)
            else:
                out.append(Action("upsert_song", isrc=a.isrc, row={"id": a.isrc, **left}))
    return out


def observe(
    mirror: Mirror,
    live: Live,
    now: datetime,
    *,
    source_ref: str | None = None,
    market: str | None = None,
) -> list[Action]:
    """Import observations only. Never run enforcement against the review baseline."""
    live = dataclasses.replace(
        live,
        playlists={
            pid: p
            for pid, p in live.playlists.items()
            if not (mirror.playlists.get(pid) and mirror.playlists[pid].kind == "archive")
        },
    )
    stamp = _iso(now)
    holds = {(pid, isrc) for pid, isrc in live.raw.get("availability_holds", [])}
    acts = [
        Action(
            "flag",
            text=f"{pid}: Spotify availability uncertain or unavailable; catalog membership retained",
        )
        for pid in sorted({pid for pid, _ in holds})
    ]
    seen = dict(live.liked)
    sources = {isrc: ("like", "liked") for isrc in live.liked}
    for lp in live.playlists.values():
        if lp.id not in mirror.playlists:
            acts.append(Action("flag", text=f"{lp.id}: playlist classification requires review"))
            continue
        row = {
            "id": lp.id,
            "name": lp.name,
            "description": lp.description,
            "snapshot_id": lp.snapshot_id,
            "last_reconciled": stamp,
        }
        if lp.id not in mirror.playlists:
            row.update(kind="curated", pinned=1)
        if lp.items is not None:
            row["track_count"] = len(lp.items)
        acts.append(Action("upsert_playlist", playlist_id=lp.id, row=row))
        members = {}
        ambiguous = set()
        for it in sorted(lp.items or [], key=lambda x: x.added_at):
            if not it.isrc:
                acts.append(Action("flag", text=f"{lp.name}: {it.name} (no ISRC or local file)"))
                continue
            seen.setdefault(it.isrc, it)
            sources.setdefault(it.isrc, ("playlist", lp.id))
            if it.isrc in members:
                ambiguous.add(it.isrc)
            members.setdefault(it.isrc, it)
        for isrc in sorted(ambiguous):
            acts.append(Action("flag", text=f"{lp.id}: {isrc} occurrence metadata requires review"))
        for isrc, it in members.items():
            if isrc in ambiguous:
                continue
            acts.append(
                Action(
                    "upsert_membership",
                    playlist_id=lp.id,
                    isrc=isrc,
                    row={
                        "id": f"{lp.id}:{isrc}",
                        "playlist_id": lp.id,
                        "song_id": isrc,
                        "spotify_track_id": it.track_id,
                        "added_at": it.added_at,
                        "deleted_at": None,
                    },
                )
            )
        if lp.items is not None:
            for pid, isrc in mirror.memberships:
                if pid == lp.id and isrc not in members and (pid, isrc) not in holds:
                    acts.append(
                        Action(
                            "delete_membership",
                            playlist_id=pid,
                            isrc=isrc,
                            row={"id": f"{pid}:{isrc}", "deleted_at": stamp},
                        )
                    )
    for isrc in sorted(set(seen) | set(mirror.songs)):
        li = live.liked.get(isrc)
        row = {"id": isrc, "liked": int(li is not None), "liked_at": li.added_at if li else None}
        if isrc not in mirror.songs:
            row["first_seen"] = stamp
            kind, ref = sources[isrc]
            acts.append(
                Action(
                    "edge",
                    isrc=isrc,
                    row={
                        "id": f"{kind}:{ref}:{isrc}",
                        "from_kind": kind,
                        "from_ref": ref,
                        "to_kind": "songs",
                        "to_ref": isrc,
                        "rel": "imported_from",
                        "asserted_by": "music-sync",
                        "detail": {"created_row": 1},
                    },
                )
            )
        acts.append(Action("upsert_song", isrc=isrc, row=row))
    # Songs seen only in unclassified playlists are not imported yet, so their
    # metadata waits too; a sparse patch for a missing song is rejected.
    catalogued = set(seen) | set(mirror.songs)
    observed = [
        a
        for a in metadata.observation_actions(
            mirror, live, now, source_ref=source_ref, market=market
        )
        if a.isrc is None or a.isrc in catalogued
    ]
    inbox_ids = {pid for pid, p in mirror.playlists.items() if p.kind == "inbox"}
    return _left(metadata.merge_actions(acts, observed), inbox_ids)


def smart_orders(mirror: Mirror, live: Live, actions: list[Action]) -> dict[str, list[str]]:
    """The order (URIs) each smart playlist holds once `actions` are applied, where it is
    known: arranged, or observed and only trimmed. The next run reuses a playlist
    unchanged since then in this order instead of reading it (mirror.pull_live)."""
    out = {}
    for pid, lp in live.playlists.items():
        p = mirror.playlists.get(pid)
        if not p or p.kind != "smart" or lp.items is None:
            continue
        mine = [a for a in actions if a.playlist_id == pid]
        arranged = [a.uris for a in mine if a.kind == "arrange_items"]
        removed = {a.uri for a in mine if a.kind == "remove_item"}
        if arranged:
            order = arranged[-1]
        elif any(a.kind in ("add_item", "readd_item", "delete_playlist") for a in mine):
            continue
        else:
            order = [it.uri for it in lp.items if it.uri not in removed]
        if None not in order and len(set(order)) == len(order):
            out[pid] = order
    return out
