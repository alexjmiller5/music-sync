"""References to individual source occurrences, never reconstructed event dates."""

import hashlib
import json

from core.mirror import item_from_raw
from core.model import Action


def occurrence_evidence(raw, source_ref, previous):
    actions, fingerprints = [], {}
    # A reused (not re-read) playlist is unchanged since its last observation.
    for pid in raw.get("reused", {}):
        if pid in previous:
            fingerprints[pid] = previous[pid]
    for pid, items in sorted(raw.get("items", {}).items()):
        isrcs = [item_from_raw(item).isrc for item in items]
        # Which songs, when and in what order: Spotify's two routes describe a song differently.
        seen = [[item.get("added_at"), isrc] for item, isrc in zip(items, isrcs)]
        digest = hashlib.sha256(json.dumps(seen).encode()).hexdigest()
        fingerprints[pid] = digest
        if previous.get(pid) == digest:
            continue
        # JSON Pointer escapes identify the original position even for duplicates,
        # absent dates and different aliases. The ID names this observation only;
        # it never claims that separate snapshots prove separate add events.
        escaped = pid.replace("~", "~0").replace("/", "~1")
        for index, isrc in enumerate(isrcs):
            if not isrc:
                continue  # unsupported items remain in the retained raw archive
            locator = f"/items/{escaped}/{index}"
            identity = hashlib.sha256(json.dumps([source_ref, locator, isrc]).encode()).hexdigest()
            actions.append(
                Action(
                    "insert_edge",
                    isrc=isrc,
                    row={
                        "id": f"spotify-occurrence:{identity}",
                        "from_kind": "takeout",
                        "from_ref": source_ref,
                        "to_kind": "songs",
                        "to_ref": isrc,
                        "rel": "evidence_of",
                        "field": None,
                        "asserted_by": "music-sync",
                        "detail": {"kind": "spotify_occurrence_observation", "locator": locator},
                    },
                )
            )
    return actions, fingerprints
