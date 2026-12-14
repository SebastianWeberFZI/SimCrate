#!/usr/bin/env python3
"""Small p2 resolver: obtain Eclipse/Palladio bundles without Tycho and without OSGi.

Slingshot and PCM exist only as p2 bundles (update sites), not in Maven
Central. For running without Eclipse we need them as a flat class path. This
tool

1. reads the p2 metadata of the given update sites (also composite repos),
2. resolves the closure over Require-Bundle and Import-Package from roots
   (bundles or MANIFEST.MF files) - highest matching version, without
   optional dependencies, without excluded bundles (UI, SWT, ...),
3. writes a lock file (lock.json) with version, source and SHA-256 and
4. then downloads the jars reproducibly (SHA-256 checked).

    p2resolve.py resolve    --config deps.json --out lock.json [--cache DIR]
    p2resolve.py fetch      --lock lock.json --dest lib/ [--cache DIR] [--from DIR]
    p2resolve.py pack       --lock lock.json --from lib/ --out mirror.zip
    p2resolve.py check      --lock lock.json             (is every jar still at its URL?)
    p2resolve.py substitute --config deps.json --lock lock.json --dest mirror/ [--cache DIR]

substitute (E62) is for the day the pinned jars are gone: it resolves again against the update
sites as they are now, keeps every locked version that can still be fetched, takes the newest
matching version otherwise, downloads the jars into --dest and writes --dest/lock.json and
--dest/DEVIATIONS.txt (every bundle that differs from the lock file). slingshot/build.sh uses
such a lock file only when it finds it next to the jars and reports the deviation.

deps.json:
    {"repositories": ["https://download.eclipse.org/releases/2025-12/202512101000/", ...],
     "roots": ["bundle:org.palladiosimulator.pcm", "manifest:path/to/MANIFEST.MF", ...],
     "provided": ["bundle:org.palladiosimulator.analyzer.slingshot.core"],   # built ourselves
     "exclude": ["^org\\\\.eclipse\\\\.ui", "\\\\.ui$", ...],
     "platform": {"osgi.os": "linux", "osgi.ws": "gtk", "osgi.arch": "x86_64"}}

Standard library only (Python 3.9+).
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import lzma
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# Packages the JDK provides itself (an Import-Package on them is satisfied).
JRE_PACKAGE_PREFIXES = (
    "java.", "javax.xml", "javax.annotation.processing", "javax.lang.model", "javax.tools", "javax.management",
    "javax.naming", "javax.net", "javax.security", "javax.crypto", "javax.script", "javax.sql", "javax.swing",
    "javax.imageio", "javax.accessibility", "javax.print", "javax.sound", "javax.rmi", "javax.transaction.xa",
    "org.w3c.dom", "org.xml.sax", "org.ietf.jgss", "sun.", "com.sun.", "jdk.", "org.omg.",
)


# ---------------------------------------------------------------------------
# OSGi versions and ranges

def parse_version(s: str) -> tuple:
    parts = (s or "0").strip().split(".", 3)
    nums = []
    for i in range(3):
        try:
            nums.append(int(parts[i]) if i < len(parts) else 0)
        except ValueError:
            nums.append(0)
    qual = parts[3] if len(parts) > 3 else ""
    return (nums[0], nums[1], nums[2], qual)


@dataclass(frozen=True)
class Range:
    low: tuple
    low_incl: bool
    high: tuple | None
    high_incl: bool

    def contains(self, v: tuple) -> bool:
        if v < self.low or (v == self.low and not self.low_incl):
            return False
        if self.high is not None and (v > self.high or (v == self.high and not self.high_incl)):
            return False
        return True


def parse_range(s: str | None) -> Range:
    s = (s or "0.0.0").strip()
    if s and s[0] in "[(":
        lo, hi = s[1:-1].split(",")
        return Range(parse_version(lo), s[0] == "[", parse_version(hi), s[-1] == "]")
    return Range(parse_version(s), True, None, False)


def vstr(v: tuple) -> str:
    return "%d.%d.%d" % v[:3] + ("." + v[3] if v[3] else "")


# ---------------------------------------------------------------------------
# p2 metadata

@dataclass
class Unit:
    id: str
    version: tuple
    repo: str
    fragment: bool = False
    packages: dict = field(default_factory=dict)            # name -> version
    requires: list = field(default_factory=list)            # (ns, name, Range, optional, filter)


def http_get(url: str, cache: Path | None) -> bytes | None:
    key = re.sub(r"[^A-Za-z0-9._-]", "_", url)
    if cache:
        f = cache / key
        if f.exists():
            data = f.read_bytes()
            return None if data == b"\0404" else data
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mlps-p2resolve"}), timeout=120) as r:
                data = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                if cache:
                    (cache / key).write_bytes(b"\0404")
                return None
            # Maven Central occasionally throttles (429) or briefly answers with 5xx
            if e.code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(2 ** attempt)
                continue
            raise
        except urllib.error.URLError as e:
            print(f"WARNING: {url} not reachable ({e.reason})", file=sys.stderr)
            return None
    if cache:
        (cache / key).write_bytes(data)
    return data


def load_xml(base: str, name: str, cache: Path | None) -> ET.Element | None:
    """name without extension, e.g. 'content' or 'compositeContent'."""
    data = http_get(base + name + ".xml.xz", cache)
    if data is not None:
        return ET.fromstring(lzma.decompress(data))
    data = http_get(base + name + ".jar", cache)
    if data is not None:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return ET.fromstring(z.read(name + ".xml"))
    data = http_get(base + name + ".xml", cache)
    if data is not None:
        return ET.fromstring(data)
    return None


def load_repo(url: str, cache: Path | None, seen: set) -> list[Unit]:
    if not url.endswith("/"):
        url += "/"
    if url in seen:
        return []
    seen.add(url)
    comp = load_xml(url, "compositeContent", cache)
    if comp is not None:
        units = []
        for child in comp.iter("child"):
            loc = child.get("location")
            units += load_repo(loc if "://" in loc else url + loc, cache, seen)
        return units
    root = load_xml(url, "content", cache)
    if root is None:
        print(f"WARNING: no p2 metadata at {url}", file=sys.stderr)
        return []
    units = []
    for u in root.iter("unit"):
        provides = u.find("provides")
        if provides is None:
            continue
        unit = Unit(u.get("id"), parse_version(u.get("version")), url)
        is_bundle = False
        for p in provides.findall("provided"):
            ns, name = p.get("namespace"), p.get("name")
            if ns == "osgi.bundle":
                is_bundle = True
            elif ns == "osgi.fragment":
                unit.fragment = True
            elif ns == "java.package":
                unit.packages[name] = parse_version(p.get("version"))
        if not is_bundle:
            continue
        req = u.find("requires")
        if req is not None:
            for r in req.findall("required"):
                ns = r.get("namespace")
                if ns not in ("osgi.bundle", "java.package"):
                    continue
                flt = r.findtext("filter") or r.get("filter")
                unit.requires.append((ns, r.get("name"), parse_range(r.get("range")),
                                      r.get("optional") == "true", flt))
        units.append(unit)
    return units


# ---------------------------------------------------------------------------
# MANIFEST.MF as a root

def read_manifest(path: Path) -> dict:
    lines, cur = [], ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.startswith(" "):
            cur += raw[1:]
        else:
            if cur:
                lines.append(cur)
            cur = raw
    if cur:
        lines.append(cur)
    out = {}
    for ln in lines:
        if ":" in ln:
            k, v = ln.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def split_clauses(value: str) -> list[str]:
    parts, cur, quoted = [], "", False
    for ch in value:
        if ch == '"':
            quoted = not quoted
        if ch == "," and not quoted:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    return parts


def manifest_requirements(path: Path) -> list:
    m = read_manifest(path)
    reqs = []
    for clause in split_clauses(m.get("Require-Bundle", "")):
        name, *attrs = [a.strip() for a in clause.split(";")]
        rng = next((a.split("=", 1)[1].strip('"') for a in attrs if a.startswith("bundle-version")), None)
        opt = any(a.replace(" ", "") == "resolution:=optional" for a in attrs)
        reqs.append(("osgi.bundle", name, parse_range(rng), opt, None))
    for clause in split_clauses(m.get("Import-Package", "")):
        names = [a.strip() for a in clause.split(";") if "=" not in a]
        attrs = [a.strip() for a in clause.split(";") if "=" in a]
        rng = next((a.split("=", 1)[1].strip('"') for a in attrs if a.startswith("version")), None)
        opt = any(a.replace(" ", "") == "resolution:=optional" for a in attrs)
        for n in names:
            reqs.append(("java.package", n, parse_range(rng), opt, None))
    return reqs


# ---------------------------------------------------------------------------
# resolution

def filter_matches(flt: str | None, platform: dict) -> bool:
    if not flt:
        return True
    for key, val in re.findall(r"\(([\w.]+)=([^)]*)\)", flt):
        if key in platform and val != platform[key] and f"(!({key}={val}))" not in flt:
            return False
    return True


def resolve(cfg: dict, cache: Path | None, prefer: dict | None = None) -> dict:
    """prefer: bundle id -> version tuple that wins over a higher matching version (substitute)."""
    prefer = prefer or {}
    seen: set = set()
    units: list[Unit] = []
    for repo in cfg["repositories"]:
        units += load_repo(repo, cache, seen)
    bundles: dict[str, list[Unit]] = {}
    packages: dict[str, list[tuple[Unit, tuple]]] = {}
    for u in units:
        if u.fragment:
            continue
        bundles.setdefault(u.id, []).append(u)
        for p, v in u.packages.items():
            packages.setdefault(p, []).append((u, v))
    for lst in bundles.values():
        lst.sort(key=lambda u: u.version, reverse=True)
    exclude = [re.compile(x) for x in cfg.get("exclude", [])]
    platform = cfg.get("platform", {"osgi.os": "linux", "osgi.ws": "gtk", "osgi.arch": "x86_64"})
    provided: dict[str, set] = {}   # bundles built ourselves: id -> exported packages
    for p in cfg.get("provided", []):
        kind, val = p.split(":", 1)
        if kind == "manifest":
            m = read_manifest(Path(val))
            bid = m.get("Bundle-SymbolicName", "").split(";")[0].strip()
            pk = {c.split(";")[0].strip() for c in split_clauses(m.get("Export-Package", ""))}
            provided[bid] = pk
        else:
            provided[val] = set()
    provided_pk = {pk for s in provided.values() for pk in s}

    selected: dict[str, Unit] = {}
    missing, excluded_needed, conflicts = [], [], []
    queue: list = []
    for r in cfg["roots"]:
        kind, val = r.split(":", 1)
        if kind == "bundle":
            name, _, rng = val.partition(";")
            queue.append(("osgi.bundle", name, parse_range(rng or None), False, None, "<root>"))
        elif kind == "manifest":
            for q in manifest_requirements(Path(val)):
                queue.append((*q, Path(val).parent.parent.name))
    while queue:
        ns, name, rng, opt, flt, why = queue.pop(0)
        if not filter_matches(flt, platform) or opt:
            continue
        if ns == "osgi.bundle":
            if name in provided:
                continue
            if name in selected:
                if not rng.contains(selected[name].version):
                    conflicts.append(f"{name} {vstr(selected[name].version)} does not match {rng} (from {why})")
                continue
            if any(x.search(name) for x in exclude):
                excluded_needed.append(f"{name} (from {why})")
                continue
            cands = [u for u in bundles.get(name, []) if rng.contains(u.version)]
            cand = next((u for u in cands if prefer.get(name) == u.version), cands[0] if cands else None)
            if cand is None:
                missing.append(f"Bundle {name} {rng} (from {why})")
                continue
            selected[name] = cand
            queue.extend((*q, name) for q in cand.requires)
        else:
            if name.startswith(JRE_PACKAGE_PREFIXES) or name in provided_pk:
                continue
            if any(name in u.packages and rng.contains(u.packages[name]) for u in selected.values()):
                continue
            provs = sorted((p for p in packages.get(name, []) if rng.contains(p[1])
                            and not any(x.search(p[0].id) for x in exclude)),
                           key=lambda p: (p[0].id in selected, prefer.get(p[0].id) == p[0].version, p[1], p[0].version),
                           reverse=True)
            if not provs:
                if packages.get(name):
                    excluded_needed.append(f"Package {name} (from {why})")
                else:
                    missing.append(f"Package {name} {rng} (from {why})")
                continue
            u = provs[0][0]
            if u.id in selected:
                continue
            selected[u.id] = u
            queue.extend((*q, u.id) for q in u.requires)
    return {
        "bundles": [{"id": u.id, "version": vstr(u.version), "repository": u.repo,
                     "url": f"{u.repo}plugins/{u.id}_{vstr(u.version)}.jar", "sha256": None}
                    for u in sorted(selected.values(), key=lambda u: u.id)],
        "missing": sorted(set(missing)), "excludedButRequired": sorted(set(excluded_needed)),
        "conflicts": sorted(set(conflicts)),
    }


def fetch(lock: dict, dest: Path, cache: Path | None, update_lock: bool, local: Path | None = None) -> int:
    """Jars as listed in the lock file into dest; first from dest, then from local (mirror), then by URL."""
    dest.mkdir(parents=True, exist_ok=True)
    bad = 0
    for b in lock["bundles"]:
        name = f"{b['id']}_{b['version']}.jar"
        target = dest / name
        data = target.read_bytes() if target.exists() else None
        if data is None and local is not None and (local / name).exists():
            data = (local / name).read_bytes()
        if data is None:
            data = http_get(b["url"], cache)
            if data is None:
                print(f"MISSING: {b['url']}", file=sys.stderr)
                bad += 1
                continue
        sha = hashlib.sha256(data).hexdigest()
        if not b.get("sha256") and not update_lock:
            print(f"SHA-256 missing in the lock file: {name} (fetch --update-lock)", file=sys.stderr)
            bad += 1
            continue
        if b.get("sha256") and b["sha256"] != sha:
            print(f"SHA-256 mismatch: {name}", file=sys.stderr)
            bad += 1
            continue
        if update_lock:
            b["sha256"] = sha
        if not target.exists():
            target.write_bytes(data)
        expand_nested(target, dest)
    return bad


def url_available(url: str) -> bool | None:
    """True/False by HTTP status (HEAD, else a one-byte GET); None if the host does not answer."""
    for method, headers in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": "mlps-p2resolve", **headers})
        for attempt in range(6):
            try:
                with urllib.request.urlopen(req, timeout=60):
                    return True
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < 5:   # throttled or briefly down
                    time.sleep(2 ** attempt)
                    continue
                if e.code in (403, 405, 501) and method == "HEAD":
                    break
                return False
            except (urllib.error.URLError, TimeoutError, OSError):
                return None
    return False


def check(lock: dict, workers: int = 4) -> list[tuple[str, bool | None]]:
    """(url, available) for every jar of the lock file, in lock order."""
    from concurrent.futures import ThreadPoolExecutor
    urls = [b["url"] for b in lock["bundles"]]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(zip(urls, ex.map(url_available, urls)))


def substitute(cfg: dict, lock: dict, dest: Path, cache: Path | None) -> tuple[dict, list[str], int]:
    """New lock file for the update sites as they are now (see the module docstring).

    Returns (new lock, deviation lines, number of jars that could not be fetched)."""
    dest.mkdir(parents=True, exist_ok=True)
    if cache:
        cache.mkdir(parents=True, exist_ok=True)
    fetch(lock, dest, cache, False)                      # what is still there lands in dest
    old = {b["id"]: b for b in lock["bundles"]}
    prefer = {i: parse_version(b["version"]) for i, b in old.items()
              if (dest / f"{i}_{b['version']}.jar").exists()}
    res = resolve(cfg, cache, prefer)
    for b in res["bundles"]:
        o = old.get(b["id"])
        if o and o["version"] == b["version"]:
            b["sha256"] = o.get("sha256")
    new = {"comment": "Substituted bundles (p2resolve.py substitute): the update sites no longer had every "
                      "jar of the lock file. Not the measured versions - see DEVIATIONS.txt.",
           "substitutedFor": hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()[:12],
           "bundles": res["bundles"]}
    bad = fetch(new, dest, cache, True)
    cur = {b["id"]: b for b in new["bundles"]}
    lines = []
    for i in sorted(set(old) | set(cur)):
        if i not in cur:
            lines.append(f"removed  {i} {old[i]['version']}")
        elif i not in old:
            lines.append(f"added    {i} {cur[i]['version']}")
        elif old[i]["version"] != cur[i]["version"]:
            lines.append(f"changed  {i} {old[i]['version']} -> {cur[i]['version']}")
    for k in ("missing", "conflicts"):        # excludedButRequired: UI bundles, as in every resolution
        lines += [f"{k}: {x}" for x in res[k]]
    same = sum(1 for i in cur if i in old and old[i]["version"] == cur[i]["version"])
    lines.insert(0, f"{same} of {len(old)} bundles as in the lock file; {len(lines)} deviation(s):")
    return new, lines, bad


def pack(lock_path: Path, src: Path, out: Path) -> int:
    """Mirror ZIP: all jars of the lock file (SHA-256 checked) plus lock.json, byte-reproducible."""
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    stamp = (2020, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for b in lock["bundles"]:
            name = f"{b['id']}_{b['version']}.jar"
            data = (src / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != b["sha256"]:
                raise SystemExit(f"SHA-256 mismatch: {name}")
            z.writestr(zipfile.ZipInfo(name, stamp), data)
        z.writestr(zipfile.ZipInfo("lock.json", stamp), lock_path.read_bytes())
    print(f"{len(lock['bundles'])} Jars -> {out}")
    return 0


def expand_nested(jar: Path, dest: Path) -> None:
    """Unpack jars from Bundle-ClassPath (e.g. lib/javolution.jar) as separate class path entries.

    OSGi loads them from the bundle; a flat class path does not see them otherwise.
    """
    with zipfile.ZipFile(jar) as z:
        try:
            mf = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
        except KeyError:
            return
        joined = re.sub(r"\r?\n ", "", mf)
        m = re.search(r"^Bundle-ClassPath:\s*(.+)$", joined, re.M)
        if not m:
            return
        for entry in split_clauses(m.group(1)):
            name = entry.split(";")[0].strip()
            if name in (".", "") or not name.endswith(".jar") or name not in z.namelist():
                continue
            out = dest / f"{jar.stem}__{Path(name).name}"
            if not out.exists():
                out.write_bytes(z.read(name))


def expand_manifests(entries: list[str], base: Path, variables: dict, skip: list) -> list[str]:
    """manifest: entries: replace ${NAME}, resolve relative to base, expand globs."""
    out = []
    for x in entries:
        if not x.startswith("manifest:"):
            out.append(x)
            continue
        pattern = re.sub(r"\$\{(\w+)\}", lambda m: variables[m.group(1)], x[len("manifest:"):])
        path = Path(pattern) if Path(pattern).is_absolute() else base / pattern
        if "*" not in pattern:
            out.append("manifest:" + str(path.resolve()))
            continue
        anchor = Path(path.anchor) if path.is_absolute() else Path(".")
        hits = sorted(anchor.glob(str(path.relative_to(anchor)) if path.is_absolute() else str(path)))
        if not hits:
            raise SystemExit(f"no MANIFEST.MF for {x}")
        for hit in hits:
            bsn = read_manifest(hit).get("Bundle-SymbolicName", "").split(";")[0].strip()
            if not any(e.search(bsn) for e in skip):
                out.append("manifest:" + str(hit.resolve()))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve")
    r.add_argument("--config", required=True, type=Path)
    r.add_argument("--out", required=True, type=Path)
    r.add_argument("--cache", type=Path)
    r.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="${NAME} in manifest: paths")
    f = sub.add_parser("fetch")
    f.add_argument("--lock", required=True, type=Path)
    f.add_argument("--dest", required=True, type=Path)
    f.add_argument("--cache", type=Path)
    f.add_argument("--from", dest="local", type=Path, help="directory with jars (mirror), before downloading")
    f.add_argument("--update-lock", action="store_true", help="write missing SHA-256 into the lock file")
    k = sub.add_parser("pack")
    k.add_argument("--lock", required=True, type=Path)
    k.add_argument("--from", dest="local", required=True, type=Path)
    k.add_argument("--out", required=True, type=Path)
    c = sub.add_parser("check")
    c.add_argument("--lock", required=True, type=Path)
    s = sub.add_parser("substitute")
    s.add_argument("--config", required=True, type=Path)
    s.add_argument("--lock", required=True, type=Path)
    s.add_argument("--dest", required=True, type=Path)
    s.add_argument("--cache", type=Path)
    s.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="${NAME} in manifest: paths")
    a = ap.parse_args()
    if a.cmd == "pack":
        return pack(a.lock, a.local, a.out)
    if a.cmd == "check":
        lock = json.loads(a.lock.read_text(encoding="utf-8"))
        res = check(lock)
        for url, ok in res:
            if not ok:
                print(("MISSING: " if ok is False else "NOT REACHABLE: ") + url)
        n = sum(1 for _, ok in res if ok)
        print(f"{n} of {len(res)} jars of {a.lock} available at their URLs")
        return 0 if n == len(res) else 1
    if a.cache:
        a.cache.mkdir(parents=True, exist_ok=True)
    if a.cmd in ("resolve", "substitute"):
        cfg = json.loads(a.config.read_text(encoding="utf-8"))
        variables = dict(v.split("=", 1) for v in a.var)
        skip = [re.compile(x) for x in cfg.get("skip", [])]
        cfg["roots"] = expand_manifests(cfg["roots"], a.config.parent, variables, skip)
        cfg["provided"] = expand_manifests(cfg.get("provided", []), a.config.parent, variables, skip)
    if a.cmd == "substitute":
        lock = json.loads(a.lock.read_text(encoding="utf-8"))
        new, lines, bad = substitute(cfg, lock, a.dest, a.cache)
        (a.dest / "lock.json").write_text(json.dumps(new, indent=1) + "\n", encoding="utf-8")
        (a.dest / "DEVIATIONS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        print(f"{len(new['bundles']) - bad} of {len(new['bundles'])} jars in {a.dest}; lock file {a.dest / 'lock.json'}")
        return 1 if bad else 0
    if a.cmd == "resolve":
        res = resolve(cfg, a.cache)
        a.out.write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
        print(f"{len(res['bundles'])} bundles; missing {len(res['missing'])}, excluded but required "
              f"{len(res['excludedButRequired'])}, conflicts {len(res['conflicts'])}")
        for k in ("missing", "excludedButRequired", "conflicts"):
            for x in res[k][:40]:
                print(f"  {k}: {x}")
        return 0
    lock = json.loads(a.lock.read_text(encoding="utf-8"))
    bad = fetch(lock, a.dest, a.cache, a.update_lock, a.local)
    if a.update_lock:
        a.lock.write_text(json.dumps(lock, indent=1) + "\n", encoding="utf-8")
    print(f"{len(lock['bundles']) - bad} of {len(lock['bundles'])} jars in {a.dest}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
