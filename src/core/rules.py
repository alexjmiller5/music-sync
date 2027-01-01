"""Playlist rules: validate, describe, and decide which songs each playlist holds.

One SQL view decides (`playlist_members.sql`): it reads the rule JSON on each playlists
row. Soma installs that text as a view; here it runs over an in-memory sqlite copy of
the mirror, so the app and the catalog cannot disagree. New rules reference playlists
by stable ID; legacy name keys stay readable for old rows only.
"""

import json
import re
import sqlite3
from pathlib import Path

from core.model import Mirror

VIEW = Path(__file__).with_name("playlist_members.sql").read_text()
MAX_DEPTH = 2  # how deep rule references nest in the view

KEYS = {
    "v",
    "deezer_genres_any",
    "mb_tags_any",
    "genre_any",
    "first_year",
    "in_playlist_any",
    "not_in_playlist",
    "in_playlist_ids_any",
    "not_in_playlist_ids",
    "captured_by",
    "include_unliked",
    "not_isrcs",
    "artists_any",
    "liked_after",
    "latest_likes",
    "latest_arrivals",
    "most_played",
    "matches_rule_ids_any",
    "not_matches_rule_ids",
}
GENRE_KEYS = {"deezer", "mb_tags_contain", "mb_tags_exact", "playlist_ids"}
CAPTURE_KINDS = {"shazam", "playlist", "like"}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RuleError(ValueError):
    pass


def _str_list(v, key):
    if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
        raise RuleError(f"{key}: non-empty list of strings required")


def validate(rule: dict) -> None:
    if not isinstance(rule, dict) or rule.get("v") != 1:
        raise RuleError("rule must be an object with v = 1")
    unknown = set(rule) - KEYS
    if unknown:
        raise RuleError(f"unknown keys: {sorted(unknown)}")
    if "latest_likes" in rule and not (
        type(rule["latest_likes"]) is int and rule["latest_likes"] > 0
    ):
        raise RuleError("latest_likes: positive integer required")
    if "most_played" in rule and not (
        type(rule["most_played"]) is int and rule["most_played"] > 0 and "latest_likes" not in rule
    ):
        raise RuleError("most_played: positive integer, not beside latest_likes")
    if "latest_arrivals" in rule and not (
        type(rule["latest_arrivals"]) is int and rule["latest_arrivals"] > 0 and len(rule) == 2
    ):
        raise RuleError("latest_arrivals: positive integer, alone in its rule")
    if "include_unliked" in rule and (
        type(rule["include_unliked"]) is not bool or rule.get("captured_by") != "shazam"
    ):
        raise RuleError("include_unliked: boolean for a Shazam rule")
    for k in (
        "not_isrcs",
        "artists_any",
        "deezer_genres_any",
        "mb_tags_any",
        "in_playlist_any",
        "not_in_playlist",
        "in_playlist_ids_any",
        "not_in_playlist_ids",
        "matches_rule_ids_any",
        "not_matches_rule_ids",
    ):
        if k in rule:
            _str_list(rule[k], k)
    if "genre_any" in rule:
        g = rule["genre_any"]
        if not isinstance(g, dict) or not g or set(g) - GENRE_KEYS:
            raise RuleError(f"genre_any: object with keys from {sorted(GENRE_KEYS)}")
        for k, v in g.items():
            _str_list(v, f"genre_any.{k}")
    if "first_year" in rule:
        fy = rule["first_year"]
        if not isinstance(fy, dict) or not fy or set(fy) - {"lt", "gte", "between"}:
            raise RuleError("first_year: object with lt / gte / between")
        for k in ("lt", "gte"):
            if k in fy and type(fy[k]) is not int:
                raise RuleError(f"first_year.{k}: int")
        if "between" in fy and not (
            isinstance(fy["between"], list)
            and len(fy["between"]) == 2
            and all(type(x) is int for x in fy["between"])
            and fy["between"][0] <= fy["between"][1]
        ):
            raise RuleError("first_year.between: [a, b]")
    if "captured_by" in rule and (
        not isinstance(rule["captured_by"], str) or rule["captured_by"] not in CAPTURE_KINDS
    ):
        raise RuleError(f"captured_by: one of {sorted(CAPTURE_KINDS)}")
    if "liked_after" in rule and not (
        isinstance(rule["liked_after"], str) and DATE_RE.match(rule["liked_after"])
    ):
        raise RuleError("liked_after: YYYY-MM-DD")


def check(
    rule: dict,
    playlist_ids: dict[str, str],
    known_ids: set[str] | None = None,
    rules_by_id: dict[str, dict] | None = None,
    pid: str | None = None,
    _seen: tuple = (),
) -> int:
    """Validate a rule against the catalog; returns how deep its references nest.
    `matches_rule_ids_any` / `not_matches_rule_ids` reuse another smart playlist's
    rule, so one predicate (say a genre) is defined once and shared."""
    validate(rule)
    if "latest_arrivals" in rule:
        raise RuleError("latest_arrivals belongs to New songs")
    known_ids = known_ids if known_ids is not None else set(playlist_ids.values())
    seen = _seen + ((pid,) if pid else ())
    depth = 0
    for key in ("matches_rule_ids_any", "not_matches_rule_ids"):
        for ref in rule.get(key, []):
            if ref not in known_ids:
                raise RuleError(f"unknown playlist ID: {ref}")
            if ref in seen:
                raise RuleError(f"rule reference cycle through {ref}")
            if not (rules_by_id or {}).get(ref):
                raise RuleError(f"{ref} is not a smart playlist")
            depth = max(
                depth, 1 + check(rules_by_id[ref], playlist_ids, known_ids, rules_by_id, ref, seen)
            )
    if depth > MAX_DEPTH:
        raise RuleError(f"rule references nest deeper than {MAX_DEPTH}")
    ids = [*rule.get("in_playlist_ids_any", []), *rule.get("not_in_playlist_ids", [])]
    ids += rule.get("genre_any", {}).get("playlist_ids", [])
    if missing := set(ids) - known_ids:
        raise RuleError(f"unknown playlist ID: {', '.join(sorted(missing))}")
    for name in [*rule.get("in_playlist_any", []), *rule.get("not_in_playlist", [])]:
        if name not in playlist_ids:
            raise RuleError(f"unknown playlist: {name}")
        if playlist_ids[name] is None:
            raise RuleError(f"ambiguous playlist: {name}; use its stable ID")
    return depth


def describe(rule: dict, synced: str, playlist_names: dict[str, str] | None = None) -> str:
    seg = ["smart"]
    if "latest_likes" in rule:
        seg.append(f"latest {rule['latest_likes']} likes")
    if "most_played" in rule:
        seg.append(f"{rule['most_played']} most played")
    for key, label in (
        ("in_playlist_ids_any", "in: "),
        ("not_in_playlist_ids", "not in: "),
        ("matches_rule_ids_any", "matches: "),
        ("not_matches_rule_ids", "not: "),
    ):
        if key in rule:
            seg.append(label + ", ".join((playlist_names or {}).get(pid, pid) for pid in rule[key]))
    if "artists_any" in rule:
        seg.append("by: " + ", ".join(rule["artists_any"]))
    if "deezer_genres_any" in rule:
        seg.append("genre: " + ", ".join(rule["deezer_genres_any"]))
    if "genre_any" in rule:
        g = rule["genre_any"]
        text = [", ".join(g["deezer"])] if "deezer" in g else []
        if "mb_tags_contain" in g:
            text.append("tags containing " + ", ".join(g["mb_tags_contain"]))
        if "mb_tags_exact" in g:
            text.append("tags " + ", ".join(g["mb_tags_exact"]))
        if "playlist_ids" in g:
            text.append(
                "in " + ", ".join((playlist_names or {}).get(pid, pid) for pid in g["playlist_ids"])
            )
        seg.append("genre: " + " or ".join(text))
    if "mb_tags_any" in rule:
        seg.append("tags: " + ", ".join(rule["mb_tags_any"]))
    if "first_year" in rule:
        fy = rule["first_year"]
        if "between" in fy:
            seg.append(f"year {fy['between'][0]}-{fy['between'][1]}")
        else:
            if "gte" in fy:
                seg.append(f"year >= {fy['gte']}")
            if "lt" in fy:
                seg.append(f"year < {fy['lt']}")
    if "in_playlist_any" in rule:
        seg.append("in: " + ", ".join(rule["in_playlist_any"]))
    if "not_in_playlist" in rule:
        seg.append("not in: " + ", ".join(rule["not_in_playlist"]))
    if "captured_by" in rule:
        seg.append(
            {"shazam": "shazamed", "playlist": "from playlists", "like": "from likes"}[
                rule["captured_by"]
            ]
        )
    if rule.get("include_unliked"):
        seg.append("includes unliked captures")
    if "liked_after" in rule:
        seg.append(f"liked after {rule['liked_after']}")
    seg.append(f"synced {synced}")
    return " · ".join(seg)[:300]


def load_sqlite(
    mirror: Mirror,
    rules_by_id: dict[str, dict],
    routable: set[str] | None = None,
) -> sqlite3.Connection:
    """The mirror as the tables the view reads. `rules_by_id`: the rule each ruled
    playlist is evaluated with. `routable`: the songs Spotify can play (default: those
    with a Spotify ID); New songs holds no other."""
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE playlists (id TEXT PRIMARY KEY, name TEXT, kind TEXT, rule TEXT, deleted_at TEXT);
        CREATE TABLE songs (id TEXT PRIMARY KEY, liked INT, liked_at TEXT, first_year INT,
            deezer_genres TEXT, mb_tags TEXT, artists TEXT, first_seen TEXT, spotify_ids TEXT,
            shazam_last_at TEXT, found_at TEXT, new_songs_left_at TEXT, play_count INT,
            itunes_play_count INT, deleted_at TEXT);
        CREATE TABLE playlist_songs (id TEXT, playlist_id TEXT, song_id TEXT, added_at TEXT, deleted_at TEXT);
        CREATE TABLE provenance (to_kind TEXT, to_ref TEXT, rel TEXT, from_kind TEXT, deleted_at TEXT);
    """)
    db.executemany(
        "INSERT INTO playlists VALUES (?,?,?,?,NULL)",
        [
            (p.id, p.name, p.kind, json.dumps(rules_by_id[p.id]) if p.id in rules_by_id else None)
            for p in mirror.playlists.values()
        ],
    )
    db.executemany(
        "INSERT INTO songs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
        [
            (
                s.id,
                s.liked,
                s.liked_at,
                s.first_year,
                json.dumps(s.deezer_genres),
                json.dumps(s.mb_tags),
                json.dumps(s.artists),
                s.first_seen,
                json.dumps(
                    s.spotify_ids if routable is None else ["routable"] * (s.id in routable)
                ),
                s.shazam_last_at,
                s.found_at,
                s.new_songs_left_at,
                s.play_count,
                s.itunes_play_count,
            )
            for s in mirror.songs.values()
        ],
    )
    db.executemany(
        "INSERT INTO playlist_songs VALUES (?,?,?,?,?)",
        [
            (m.id, m.playlist_id, m.isrc, m.added_at, m.deleted_at)
            for m in [*mirror.memberships.values(), *mirror.deleted_memberships]
        ],
    )
    db.executemany(
        "INSERT INTO provenance VALUES ('songs',?,'imported_from',?,NULL)", list(mirror.captures)
    )
    db.executescript(VIEW)
    return db


def ranked(
    mirror: Mirror,
    playlist_ids: dict[str, str],
    errors: dict[str, str] | None = None,
    *,
    inbox_cap: int = 100,
    routable: set[str] | None = None,
) -> dict[str, list[str]]:
    """Each ruled playlist's songs in playlist order: every smart playlist, and New
    songs (its own `latest_arrivals` rule, or the `inbox_cap` latest arrivals)."""
    playlist_ids = dict(playlist_ids)
    current_names = {}
    for p in mirror.playlists.values():
        if p.name in current_names and current_names[p.name] != p.id:
            playlist_ids[p.name] = None
        current_names[p.name] = p.id
    smart_rules = {p.id: p.rule for p in mirror.playlists.values() if p.kind == "smart"}
    known = set(mirror.playlists)
    valid = {}
    for p in mirror.playlists.values():
        if p.kind == "inbox":
            valid[p.id] = p.rule or {"v": 1, "latest_arrivals": inbox_cap}
        if p.kind != "smart":
            continue
        try:
            check(p.rule, playlist_ids, known, smart_rules, p.id)
            valid[p.id] = p.rule
        except RuleError as e:
            if errors is None:
                raise
            errors[p.id] = str(e)
    # A rule that refers to a rule with an error cannot be decided either.
    out: dict[str, list[str]] = {pid: [] for pid in valid}
    rows = load_sqlite(mirror, valid, routable).execute(
        "SELECT playlist_id, song_id FROM playlist_members "
        "WHERE position IS NOT NULL ORDER BY playlist_id, position"
    )
    for pid, isrc in rows:
        out[pid].append(isrc)
    return out


def evaluate(
    mirror: Mirror, playlist_ids: dict[str, str], errors: dict[str, str] | None = None
) -> dict[str, set[str]]:
    """The songs each smart playlist's rule matches."""
    kinds = {p.id: p.kind for p in mirror.playlists.values()}
    return {
        pid: set(songs)
        for pid, songs in ranked(mirror, playlist_ids, errors).items()
        if kinds[pid] == "smart"
    }
