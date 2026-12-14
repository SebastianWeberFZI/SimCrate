"""Tests for p2resolve.py without network (python3 -m unittest discover -s tools/p2)."""
import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import p2resolve as p2  # noqa: E402

MANIFEST = """Manifest-Version: 1.0
Bundle-SymbolicName: org.example.a;singleton:=true
Require-Bundle: org.eclipse.core.runtime,
 org.example.b;bundle-version="[1.0.0,2.0.0)",
 org.example.opt;resolution:=optional
Import-Package: javax.inject;version="1.0.0",
 java.util.function,
 org.example.pkg;version="[2.0,3)"
"""


def bundle_jar(path: Path, bsn: str, classpath: str | None = None, nested: dict | None = None) -> None:
    mf = f"Manifest-Version: 1.0\nBundle-SymbolicName: {bsn}\n"
    if classpath:
        mf += f"Bundle-ClassPath: {classpath}\n"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/MANIFEST.MF", mf)
        for name, data in (nested or {}).items():
            z.writestr(name, data)


class VersionTest(unittest.TestCase):
    def test_ranges(self):
        r = p2.parse_range("[1.0.0,2.0.0)")
        self.assertTrue(r.contains(p2.parse_version("1.0.0")))
        self.assertTrue(r.contains(p2.parse_version("1.9.9.v2026")))
        self.assertFalse(r.contains(p2.parse_version("2.0.0")))
        self.assertTrue(p2.parse_range("1.2").contains(p2.parse_version("7.0.0")))
        self.assertFalse(p2.parse_range("1.2").contains(p2.parse_version("1.1.9")))
        self.assertEqual(p2.vstr(p2.parse_version("6.0.0.202610010004")), "6.0.0.202610010004")


class ManifestTest(unittest.TestCase):
    def test_requirements(self):
        with tempfile.TemporaryDirectory() as d:
            mf = Path(d) / "MANIFEST.MF"
            mf.write_text(MANIFEST, encoding="utf-8")
            reqs = {(ns, name): (rng, opt) for ns, name, rng, opt, _ in p2.manifest_requirements(mf)}
        self.assertIn(("osgi.bundle", "org.eclipse.core.runtime"), reqs)
        self.assertTrue(reqs[("osgi.bundle", "org.example.opt")][1])
        self.assertFalse(reqs[("osgi.bundle", "org.example.b")][0].contains(p2.parse_version("2.0.0")))
        self.assertIn(("java.package", "javax.inject"), reqs)
        self.assertIn(("java.package", "org.example.pkg"), reqs)

    def test_split_clauses_keeps_quoted_commas(self):
        self.assertEqual(p2.split_clauses('a;version="[1,2)",b'), ['a;version="[1,2)"', "b"])


class ExpandTest(unittest.TestCase):
    def test_glob_variables_and_skip(self):
        with tempfile.TemporaryDirectory() as d:
            fork = Path(d) / "fork"
            for bsn in ("org.x.core", "org.x.ui", "org.x.ui.events"):
                (fork / "bundles" / bsn / "META-INF").mkdir(parents=True)
                (fork / "bundles" / bsn / "META-INF" / "MANIFEST.MF").write_text(
                    f"Bundle-SymbolicName: {bsn};singleton:=true\n", encoding="utf-8")
            out = p2.expand_manifests(["manifest:${FORK}/bundles/*/META-INF/MANIFEST.MF", "bundle:org.y"],
                                      Path(d), {"FORK": str(fork)}, [p2.re.compile(r"^org\.x\.ui$")])
        names = sorted(Path(x[len("manifest:"):]).parent.parent.name for x in out if x.startswith("manifest:"))
        self.assertEqual(names, ["org.x.core", "org.x.ui.events"])
        self.assertIn("bundle:org.y", out)


class FetchPackTest(unittest.TestCase):
    def test_round_trip_offline(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "src"
            src.mkdir()
            bundle_jar(src / "org.a_1.0.0.jar", "org.a", "., lib/inner.jar", {"lib/inner.jar": b"inner"})
            bundle_jar(src / "org.b_2.0.0.jar", "org.b")
            lock = {"bundles": [
                {"id": "org.a", "version": "1.0.0", "url": "http://127.0.0.1:9/a.jar",
                 "sha256": hashlib.sha256((src / "org.a_1.0.0.jar").read_bytes()).hexdigest()},
                {"id": "org.b", "version": "2.0.0", "url": "http://127.0.0.1:9/b.jar",
                 "sha256": hashlib.sha256((src / "org.b_2.0.0.jar").read_bytes()).hexdigest()},
            ]}
            (d / "lock.json").write_text(json.dumps(lock), encoding="utf-8")
            p2.pack(d / "lock.json", src, d / "m1.zip")
            p2.pack(d / "lock.json", src, d / "m2.zip")
            self.assertEqual((d / "m1.zip").read_bytes(), (d / "m2.zip").read_bytes())
            mirror = d / "mirror"
            with zipfile.ZipFile(d / "m1.zip") as z:
                z.extractall(mirror)
            self.assertEqual(p2.fetch(lock, d / "lib", None, False, mirror), 0)
            self.assertTrue((d / "lib" / "org.a_1.0.0__inner.jar").exists())   # Bundle-ClassPath unpacked
            # a wrong checksum is rejected
            lock["bundles"][1]["sha256"] = "0" * 64
            (d / "lib" / "org.b_2.0.0.jar").unlink()
            self.assertEqual(p2.fetch(lock, d / "lib", None, False, mirror), 1)


CONTENT = """<?xml version="1.0"?>
<repository><units>
 <unit id="org.a" version="1.0.0"><provides><provided namespace="osgi.bundle" name="org.a" version="1.0.0"/></provides>
  <requires><required namespace="osgi.bundle" name="org.b" range="[2.0.0,3.0.0)"/></requires></unit>
 <unit id="org.a" version="1.1.0"><provides><provided namespace="osgi.bundle" name="org.a" version="1.1.0"/></provides>
  <requires><required namespace="osgi.bundle" name="org.b" range="[2.0.0,3.0.0)"/></requires></unit>
 <unit id="org.b" version="2.0.0"><provides><provided namespace="osgi.bundle" name="org.b" version="2.0.0"/></provides></unit>
</units></repository>
"""


class SubstituteTest(unittest.TestCase):
    """E62: a vanished jar is replaced by the newest matching version, an available one is kept."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        repo = self.d / "repo"
        (repo / "plugins").mkdir(parents=True)
        (repo / "content.xml").write_text(CONTENT, encoding="utf-8")
        for name in ("org.a_1.0.0", "org.a_1.1.0", "org.b_2.0.0"):
            bundle_jar(repo / "plugins" / f"{name}.jar", name.split("_")[0])
        self.repo = repo.as_uri() + "/"
        self.cfg = {"repositories": [self.repo], "roots": ["bundle:org.a"]}
        self.lock = {"bundles": [
            {"id": i, "version": v, "repository": self.repo, "url": f"{self.repo}plugins/{i}_{v}.jar",
             "sha256": hashlib.sha256((repo / "plugins" / f"{i}_{v}.jar").read_bytes()).hexdigest()}
            for i, v in (("org.a", "1.0.0"), ("org.b", "2.0.0"))]}

    def tearDown(self):
        self.tmp.cleanup()

    def test_keeps_available_locked_versions(self):
        self.assertEqual(p2.resolve(self.cfg, None)["bundles"][0]["version"], "1.1.0")   # newest without prefer
        new, lines, bad = p2.substitute(self.cfg, self.lock, self.d / "m", None)
        self.assertEqual(bad, 0)
        self.assertEqual([(b["id"], b["version"]) for b in new["bundles"]], [("org.a", "1.0.0"), ("org.b", "2.0.0")])
        self.assertEqual(lines, ["2 of 2 bundles as in the lock file; 0 deviation(s):"])

    def test_replaces_a_vanished_jar(self):
        (Path(self.tmp.name) / "repo" / "plugins" / "org.a_1.0.0.jar").unlink()
        new, lines, bad = p2.substitute(self.cfg, self.lock, self.d / "m", None)
        self.assertEqual(bad, 0)
        self.assertEqual([(b["id"], b["version"]) for b in new["bundles"]], [("org.a", "1.1.0"), ("org.b", "2.0.0")])
        self.assertIn("changed  org.a 1.0.0 -> 1.1.0", lines)
        self.assertTrue(all(b["sha256"] for b in new["bundles"]))
        self.assertTrue((self.d / "m" / "org.a_1.1.0.jar").exists())

    def test_check_reports_missing(self):
        (Path(self.tmp.name) / "repo" / "plugins" / "org.b_2.0.0.jar").unlink()
        res = dict(p2.check(self.lock))
        self.assertTrue(res[self.lock["bundles"][0]["url"]])
        self.assertFalse(res[self.lock["bundles"][1]["url"]])


if __name__ == "__main__":
    unittest.main()
