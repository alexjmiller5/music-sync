"""Load a Spotify "Extended streaming history" export (operator tool; README, Listening history).

    uv run scripts/plays.py status
    uv run scripts/plays.py records <export.zip> | soma stream import spotify_plays
    uv run scripts/plays.py count <export.zip>

`records` prints the plays that are not in Soma from an earlier export, one JSON per line,
without IP addresses. `count` then makes the export the truth for play counts up to its
end. Run them in that order: `count` moves the mark `records` starts from.
"""

import json
import sys
import zipfile
from pathlib import Path

import modal

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from core import plays  # noqa: E402


def read(path: str) -> list[dict]:
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if "Streaming_History_" in n and n.endswith(".json")]
        if not names:
            sys.exit("no Streaming_History files: this is not an Extended streaming history export")
        return plays.export_records([row for n in names for row in json.loads(z.read(n))])


def remote(body: dict) -> dict:
    return modal.Function.from_name("music-sync", "worker").remote("plays", body)


def main(argv: list[str]) -> int:
    match argv:
        case ["status"]:
            print(json.dumps(remote({"action": "status"}), indent=2))
        case ["records", path]:
            loaded = remote({"action": "status"})["export_end"] or ""
            for r in read(path):
                if plays._stamp(r["ts"]) > loaded:
                    print(json.dumps({"source": "spotify_export", **r}, ensure_ascii=False))
        case ["count", path]:
            tally = plays.export_tally(read(path))
            print(json.dumps(remote({"action": "export", "tally": tally}), indent=2))
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
