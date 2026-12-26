"""Create or update this app's Healthchecks.io checks from core/alerts.py. Idempotent.

Prints the HEALTHCHECKS value for the ENV item: JSON of check name to ping URL.

Usage: HEALTHCHECKS_API_KEY=<project read-write key> uv run scripts/healthchecks.py
"""

import json
import os
import sys

import httpx

sys.path.insert(0, "src")
from core.alerts import CHECKS  # noqa: E402

API = "https://healthchecks.io/api/v3/checks/"


def main() -> None:
    headers = {"X-Api-Key": os.environ["HEALTHCHECKS_API_KEY"]}
    urls = {}
    for key, check in CHECKS.items():
        body = {
            "name": check.name,
            "slug": f"music-sync-{key}",
            "desc": check.fix,
            "timeout": check.timeout,
            "grace": check.grace,
            "channels": "*",
            "unique": ["slug"],
        }
        response = httpx.post(API, headers=headers, json=body, timeout=30)
        response.raise_for_status()
        urls[key] = response.json()["ping_url"]
    print(json.dumps(urls))


if __name__ == "__main__":
    main()
