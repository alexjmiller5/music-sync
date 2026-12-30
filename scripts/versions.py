"""Album versions of liked songs (operator tool; core/versions.py).

    uv run scripts/versions.py scan [--restart]        # look up the library, or continue
    uv run scripts/versions.py scan --recheck          # look the proposed swaps up again
    uv run scripts/versions.py report                  # the proposed swaps, as JSON
    uv run scripts/versions.py pick <isrc> <track id>  # use this copy
    uv run scripts/versions.py pick <isrc> keep        # keep the copy in use
    uv run scripts/versions.py picks <file.json>       # {"<isrc>": "<track id>" or "keep"}

`scan` and `report` change nothing in Spotify. A pick is applied by the next minute's run.
"""

import json
import sys
from pathlib import Path

import modal


def remote(name: str, *args, **kwargs):
    return modal.Function.from_name("music-sync", name).remote(*args, **kwargs)


def main(argv: list[str]) -> int:
    match argv:
        case ["scan", *rest] if rest in ([], ["--restart"], ["--recheck"]):
            out = remote("version_scan", **{flag[2:]: True for flag in rest})
        case ["report"]:
            out = remote("worker", "versions", {"action": "report"})
        case ["pick", isrc, choice]:
            out = remote("worker", "versions", {"action": "pick", "answers": {isrc: choice}})
        case ["picks", path]:
            answers = json.loads(Path(path).read_text())
            out = remote("worker", "versions", {"action": "pick", "answers": answers})
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
