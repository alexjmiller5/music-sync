"""Playlist folders: the Soma table `playlist_folders` and the `folder_id` of `playlists`
(the owner's) and `followed_playlists` (everyone else's), kept the same as the folders in
Spotify's sidebar.

Either side can change them. What both showed after the last sync tells a Soma edit from a
Spotify one; when both changed the same thing, Soma wins. Only folder markers are ever
added or removed, playlists are only moved, so no edit here can lose a playlist. Spotify
decides the order inside a folder; Soma holds none.

A playlist leaves the library only in Spotify; its Soma row is then marked deleted here.

Spotify's library is one flat list where a folder is a start and an end marker. Only the
web player's route can read or edit it.
"""

import gzip
import hashlib
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, unquote_plus

from core import archive

TOP = (None, None)


def _key(settings) -> str:
    return f"music-sync/folders/{settings.workspace}.json.gz"


def spotify_id(row_id: str | None) -> str | None:
    """A folder's ID in Spotify (16 hex digits), for a row that may have been made in Soma."""
    if not row_id or re.fullmatch(r"[0-9a-f]{16}", row_id):
        return row_id or None
    return hashlib.sha256(row_id.encode()).hexdigest()[:16]


def _name(text: str) -> str:
    return " ".join(text.split())


def _start(fid: str, name: str) -> str:
    return f"spotify:start-group:{fid}:{quote(name, safe="!'()*").replace('%20', '+')}"


def _marker(uri: str) -> tuple[str, str] | None:
    parts = uri.split(":", 3)
    return (parts[1], parts[2]) if parts[1] in ("start-group", "end-group") else None


def tree(uris: list[str]) -> tuple[dict, dict]:
    """The folders ({id: (name, parent)}) and where each playlist sits ({id: folder})."""
    folders, playlists, inside = {}, {}, []
    for uri in uris:
        match _marker(uri):
            case ("start-group", fid):
                if fid in folders:
                    raise ValueError("Spotify library: a folder appears twice")
                name = _name(unquote_plus((uri.split(":", 3) + [""])[3]))
                folders[fid] = (name, inside[-1] if inside else None)
                inside.append(fid)
            case ("end-group", fid):
                if not inside or inside.pop() != fid:
                    raise ValueError("Spotify library: folders overlap")
            case _:
                if uri.startswith("spotify:playlist:"):
                    playlists[uri.split(":")[2]] = inside[-1] if inside else None
    if inside:
        raise ValueError("Spotify library: a folder never ends")
    return folders, playlists


def merge(soma: dict, base: dict, spotify: dict) -> dict:
    """Per thing: Soma's value where Soma changed it since the last sync, else Spotify's."""
    return {
        key: soma.get(key) if soma.get(key) != base.get(key) else spotify.get(key)
        for key in {*soma, *base, *spotify}
    }


def settle(folders: dict, playlists: dict, known: dict) -> tuple[dict, dict]:
    """The wanted folders without loops or gaps: what sat in a deleted folder moves up."""

    def up(fid):
        seen = set()
        while fid and not folders.get(fid) and fid not in seen:
            seen.add(fid)
            fid = (known.get(fid) or TOP)[1]
        return fid if folders.get(fid) else None

    want = {fid: (f[0], up(f[1])) for fid, f in folders.items() if f}
    for fid in want:
        at, seen = want[fid][1], {fid}
        while at and at not in seen:
            seen.add(at)
            at = want[at][1]
        if at == fid:
            want[fid] = (want[fid][0], None)
    return want, {pid: up(fid) for pid, fid in playlists.items()}


def depth(folders: dict, fid: str) -> int:
    parent = folders[fid][1]
    return 1 + depth(folders, parent) if parent else 0


def edits(uris: list[str], folders: dict, playlists: dict) -> list[dict]:
    """The operations that turn the library list into the wanted folders and placements."""
    rows, ops = list(uris), []

    def index(kind, fid):
        return next(i for i, uri in enumerate(rows) if _marker(uri) == (kind, fid))

    def drop(i):
        assert _marker(rows[i])  # a playlist is never removed
        ops.append({"kind": "REM", "rem": {"fromIndex": i, "length": 1}})
        del rows[i]

    def add(i, items):
        ops.append({"kind": "ADD", "add": {"fromIndex": i, "items": [{"uri": u} for u in items]}})
        rows[i:i] = items

    def move(i, length, to):
        ops.append({"kind": "MOV", "mov": {"fromIndex": i, "length": length, "toIndex": to}})
        part = rows[i : i + length]
        del rows[i : i + length]
        to -= length * (to > i)
        rows[to:to] = part

    def first_folder():
        return next((i for i, uri in enumerate(rows) if _marker(uri)), len(rows))

    now, _ = tree(rows)
    for fid in now.keys() - folders.keys():
        drop(index("end-group", fid))
        drop(index("start-group", fid))
    for fid in sorted(folders, key=lambda f: depth(folders, f)):  # parents before children
        name, parent = folders[fid]
        if fid not in now:
            place = index("end-group", parent) if parent else first_folder()
            add(place, [_start(fid, name), f"spotify:end-group:{fid}"])
            continue
        if now[fid][0] != name:
            start = index("start-group", fid)
            drop(start)
            add(start, [_start(fid, name)])
        if tree(rows)[0][fid][1] != parent:
            start = index("start-group", fid)
            length = index("end-group", fid) + 1 - start
            move(start, length, index("end-group", parent) if parent else first_folder())
    for pid, fid in playlists.items():
        if tree(rows)[1][pid] != fid:
            at = rows.index(f"spotify:playlist:{pid}")
            move(at, 1, index("end-group", fid) if fid else 0)

    done, placed = tree(rows)
    kept = sorted(u for u in rows if not _marker(u)) == sorted(u for u in uris if not _marker(u))
    if done != folders or not kept or any(placed[p] != f for p, f in playlists.items()):
        raise ValueError("playlist folders: the planned edit does not add up")
    return ops


def sync(settings, spotify, hub) -> dict:
    """Bring both sides together; returns how much changed on each."""
    library = spotify.get_library_list()
    if library is None:  # no web route, or it is closed: folders wait for the next sync
        return {"skipped": True}
    revision, uris, followed = library
    there, placed = tree(uris)
    rows = hub.scan("playlist_folders", ["id", "name", "parent_id", "deleted_at"])
    own = {
        r["id"]: r["folder_id"]
        for r in hub.scan("playlists", ["id", "folder_id", "deleted_at"])
        if not r["deleted_at"]
    }
    others = {
        r["id"]: r
        for r in hub.scan("followed_playlists", ["id", "name", "owner", "folder_id", "deleted_at"])
        if not r["deleted_at"]
    }
    followed = {pid: about for pid, about in followed.items() if pid not in own}
    lists = {pid: fid for pid, fid in own.items() if pid in placed}
    lists |= {pid: others[pid]["folder_id"] if pid in others else None for pid in followed}
    raw = archive.get(settings, _key(settings))
    state = json.loads(gzip.decompress(raw)) if raw else None
    # The first sync has nothing to compare with, so Spotify's folders are taken over.
    base = {k: tuple(v) for k, v in state["folders"].items()} if state else there
    held = {pid: spotify_id(fid) for pid, fid in lists.items()}
    soma = dict(base)  # only a deleted row deletes a folder, never a missing one
    for r in rows:
        parent = spotify_id(r["parent_id"])
        soma[spotify_id(r["id"])] = None if r["deleted_at"] else (_name(r["name"]), parent)
    last = {pid: state["playlists"].get(pid) for pid in held} if state else held
    wanted = merge(held, last, {pid: placed[pid] for pid in held})
    folders, wanted = settle(merge(soma, base, there), wanted, {**base, **there})

    ops = edits(uris, folders, wanted)
    if ops:
        spotify.edit_library_list(revision, ops)

    ids = {spotify_id(r["id"]): r["id"] for r in rows}
    live = {spotify_id(r["id"]): r for r in rows if not r["deleted_at"]}
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    changed = [{"id": ids[fid], "deleted_at": now} for fid in live if fid not in folders]
    for fid in sorted(folders, key=lambda f: depth(folders, f)):
        name, parent = folders[fid]
        row = {"name": name, "parent_id": ids.get(parent, parent)}
        if fid not in live or any(live[fid][k] != v for k, v in row.items()):
            changed.append({"id": ids.get(fid, fid), **row, "deleted_at": None})
    moved = [
        {"id": pid, "folder_id": ids.get(fid, fid)}
        for pid, fid in wanted.items()
        if pid in own and own[pid] != ids.get(fid, fid)
    ]
    # Only a playlist the library held last time was removed from it.
    seen = state["playlists"] if state else {}
    moved += [{"id": p, "deleted_at": now} for p in own if p in seen and p not in placed]
    listed = [{"id": p, "deleted_at": now} for p in others if p not in followed]
    for pid, about in followed.items():
        row = {k: v or "Unavailable" for k, v in about.items()}
        row["folder_id"] = ids.get(wanted[pid], wanted[pid])
        if pid not in others or any(others[pid][k] != v for k, v in row.items()):
            listed.append({"id": pid, **row, "deleted_at": None})
    hub.push("playlist_folders", changed)
    hub.push("playlists", moved)
    hub.push("followed_playlists", listed)
    state = {"folders": folders, "playlists": wanted}
    archive.put(settings, _key(settings), gzip.compress(json.dumps(state).encode()))
    return {"spotify": len(ops), "soma": len(changed) + len(moved) + len(listed)}
