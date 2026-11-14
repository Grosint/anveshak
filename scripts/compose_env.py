#!/usr/bin/env python3
"""Print one environment value of one service, as compose resolves it.

Reads the JSON of `docker compose config --format json` on stdin, so the value
is the one the container gets: .env, then the deployment profile, then the
compose default. Grepping .env misses the profile, which wins (ADR 0010).

Usage:
    docker compose ... config --format json | python3 scripts/compose_env.py SERVICE VAR

Prints the value, or nothing when the service does not set VAR. Exits 1 when
stdin is not compose JSON or the service does not exist, so a Makefile recipe
fails loudly rather than acting on an empty string it did not expect.
"""

from __future__ import annotations

import json
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: compose_env.py SERVICE VAR", file=sys.stderr)
        return 2
    service, var = argv[1], argv[2]
    try:
        config = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"compose_env: stdin is not compose JSON: {exc}", file=sys.stderr)
        return 1
    services = config.get("services", {})
    if service not in services:
        print(f"compose_env: no service {service!r} in the compose config", file=sys.stderr)
        return 1
    environment = services[service].get("environment") or {}
    value = environment.get(var)
    print("" if value is None else value)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
