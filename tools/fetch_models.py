#!/usr/bin/env python3
"""Fetch the upstream files of the Palladio example model and check them against models/SOURCE.sha256.

SimCrate does not redistribute the example model `Minimum_Project_Example` of
PalladioSimulator/Palladio-Example-Models; it references it at the commit pinned in
models/upstream.env and downloads its files into models/Minimum_Project/, next to SimCrate's own
additions (usage model and monitoring). Files that are already present are only checked.

  python3 tools/fetch_models.py [--models DIR]

Standard library only. Exit code 0 if every file of models/SOURCE.sha256 is present with its
checksum, 1 otherwise.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.request

RAW = "https://raw.githubusercontent.com/{repo}/{commit}/{dir}/{file}"


def read_env(path: str) -> dict[str, str]:
    env = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip()
    return env


def read_sums(path: str) -> dict[str, str]:
    sums = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                digest, name = line.split(None, 1)
                sums[name.strip().lstrip("*")] = digest
    return sums


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "models"))
    args = ap.parse_args(argv)
    models = os.path.abspath(args.models)
    env = read_env(os.path.join(models, "upstream.env"))
    sums = read_sums(os.path.join(models, "SOURCE.sha256"))
    target = os.path.join(models, env["MODEL_DIR"])
    os.makedirs(target, exist_ok=True)
    for name in env["UPSTREAM_FILES"].split():
        rel = f"{env['MODEL_DIR']}/{name}"
        dest = os.path.join(models, rel)
        if os.path.exists(dest):
            continue
        url = RAW.format(repo=env["UPSTREAM_REPO"], commit=env["UPSTREAM_COMMIT"], dir=env["UPSTREAM_DIR"], file=name)
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read()
        digest = hashlib.sha256(data).hexdigest()
        if digest != sums.get(rel):
            print(f"FAIL {rel}: {url} has SHA-256 {digest}, expected {sums.get(rel)}", file=sys.stderr)
            return 1
        with open(dest, "wb") as f:
            f.write(data)
        print(f"fetched {rel} ({len(data)} bytes)")
    bad = [rel for rel, digest in sums.items()
           if not os.path.exists(os.path.join(models, rel)) or sha256(os.path.join(models, rel)) != digest]
    for rel in bad:
        print(f"FAIL {rel}: missing or checksum differs", file=sys.stderr)
    if not bad:
        print(f"OK   {len(sums)} model files match models/SOURCE.sha256")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
