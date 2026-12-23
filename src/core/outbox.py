"""Create-only history rows wait here, so a slow catalog never holds up music.

One object per hub insert batch. Row IDs are deterministic, so a batch sent twice
only reports its rows as existing.
"""

import gzip
import json
import time

from core import archive

BATCH = 100


def _prefix(settings) -> str:
    return f"music-sync/evidence-outbox/{settings.workspace}/"


def put(settings, name: str, rows: list[dict]) -> None:
    for index in range(0, len(rows), BATCH):
        archive.put(
            settings,
            f"{_prefix(settings)}{name}-{index:06d}.json.gz",
            gzip.compress(json.dumps(rows[index : index + BATCH]).encode()),
        )


def drain(settings, hub, deadline: float | None = None) -> dict:
    """Send waiting batches oldest first; a failure leaves the rest for the next call."""
    sent, waiting = 0, sorted(archive.keys(settings, _prefix(settings)))
    for index, key in enumerate(waiting):
        if deadline is not None and time.monotonic() > deadline:
            return {"rows": sent, "batches_left": len(waiting) - index}
        rows = json.loads(gzip.decompress(archive.get(settings, key)))
        hub.insert_rows("provenance", rows)
        archive.delete(settings, key)
        sent += len(rows)
    return {"rows": sent, "batches_left": 0}
