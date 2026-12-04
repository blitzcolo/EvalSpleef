#!/usr/bin/env python3
"""Build several environment templates in one go through ``spleef templates build``.

The Template Builder lives in the control plane (TECH-DESIGN 7.6): it builds through
the carrier, measures ``env-fingerprint`` inside the built template and records the
build in ``templates/registry.json`` under (environment, carrier). This script only
loops over environments; ``--all`` picks every ``templates/<env>`` with a Dockerfile.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = REPO_ROOT / "templates"
SPLEEF = Path(sys.executable).with_name("spleef")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env", action="append", dest="envs", default=[], help="repeatable")
    parser.add_argument(
        "--all", action="store_true", help="every templates/<env> with a Dockerfile"
    )
    parser.add_argument("--carrier", default="docker", help="sandbox instance or adapter name")
    parser.add_argument("--built-at", default=None, help="ISO 8601 build time (default: now)")
    parser.add_argument("--registry", default=str(TEMPLATES_DIR / "registry.json"))
    parser.add_argument("--no-cache", action="store_true", help="resolve every package anew")
    args = parser.parse_args()

    envs = (
        sorted(d.name for d in TEMPLATES_DIR.iterdir() if (d / "Dockerfile").is_file())
        if args.all
        else args.envs
    )
    if not envs:
        parser.error("name at least one --env, or pass --all")
    built_at = args.built_at or datetime.now(UTC).isoformat()
    for env_id in envs:
        argv = [
            str(SPLEEF),
            "templates",
            "build",
            "--env",
            env_id,
            "--carrier",
            args.carrier,
            "--templates-dir",
            str(TEMPLATES_DIR),
            "--templates-registry",
            args.registry,
            "--built-at",
            built_at,
        ]
        if args.no_cache:
            argv.append("--no-cache")
        code = subprocess.run(argv, check=False).returncode
        if code != 0:
            return code
    return 0


if __name__ == "__main__":
    sys.exit(main())
