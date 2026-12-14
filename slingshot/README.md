# Slingshot without Eclipse

Builds Slingshot with the standalone changes and its p2 dependencies into a flat
class path and checks that runs with a fixed seed are reproducible: upstream
Slingshot at a pinned commit plus `patches/standalone.patch`, checked against the
Git tree of the fork the patch was made from.
Background and rationale: [E12, E62](../docs/DECISIONS.md).

```sh
sh slingshot/build.sh                # -> slingshot/build/classpath.txt
sh slingshot/test/determinism.sh     # acceptance test: seed 0 twice byte-identical, = reference, seed 10 different
```

Prerequisites: Java 21, Python 3.9+, git; network access to `download.eclipse.org`,
`updatesite.palladio-simulator.com` and GitHub.

| File | Contents |
|---|---|
| `fork.env` | upstream URL and commit, the patch, the expected tree; the fork and its commit; the release repository of the jar mirror |
| `patches/standalone.patch` | the standalone changes (`git diff --binary <upstream> <fork>` with a header) |
| `deps.json` | update sites, roots (manifests of the fork and of the compat module), exclusions |
| `lock.json` | resolved bundles with version, URL and SHA-256 |
| `build.sh` | fetch upstream and apply the patch (tree checked), download jars (checked; missing ones reported on `SOURCE PROBLEM:` lines), compile with ECJ, one jar per bundle |
| `compat/` | MLPS compat: `semanticspd` binding without SPD adjustment (D18) |
| `test/` | acceptance test with `models/Minimum_Project`, reference checksums |

## A run by hand

```sh
python3 tools/fetch_models.py      # the upstream files of the example model (once)
CP=$(tr '\n' ':' < slingshot/build/classpath.txt)
java -cp "$CP" org.palladiosimulator.analyzer.slingshot.standalone.SlingshotStandalone \
  --model models/Minimum_Project/default.allocation \
  --model models/Minimum_Project/fallstudie.usagemodel \
  --model models/Minimum_Project/mlps.monitorrepository \
  --simTime 20000 --seed 0 --out results
```

Result: one CSV file per measuring point and metric (`;`-separated, values with
`Double.toString`). Further options: README of the bundle in the fork.

## Renew the lock file

When the fork needs other dependencies or newer Palladio versions
are wanted:

```sh
git clone -b standalone https://github.com/SebastianWeberFZI/Palladio-Analyzer-Slingshot.git /tmp/fork
python3 tools/p2/p2resolve.py resolve --config slingshot/deps.json --out slingshot/lock.json --var FORK=/tmp/fork
python3 tools/p2/p2resolve.py fetch --lock slingshot/lock.json --dest slingshot/build/lib --update-lock
```

Then set `fork.env` to the new commit and renew the patch and the tree:

```sh
U=8bf9adc0a85e75e8043f3aa696be010708070429   # SLINGSHOT_UPSTREAM_COMMIT
git -C /tmp/fork diff --binary $U <new fork commit>   # replaces everything below the header of patches/standalone.patch
git -C /tmp/fork rev-parse '<new fork commit>^{tree}' # -> SLINGSHOT_TREE
```

Build, run the acceptance test and – if the results are allowed to change – rewrite
`test/expected.sha256`. After the merge, `slingshot-lib.yml` creates the mirror.

## When jars are gone (E62)

The Palladio nightly update site keeps only recent builds. `python3 tools/p2/p2resolve.py check --lock
slingshot/lock.json` says which jars are no longer at their URL. `build.sh` takes them from
`slingshot/mirror/` (jars or `slingshot-lib-<id>.zip`), else from the release of `SLINGSHOT_LIB_REPO`
(gh CLI). Without both it stops with the list. `p2resolve.py substitute --config slingshot/deps.json
--lock slingshot/lock.json --dest slingshot/mirror --var FORK=<checkout>` resolves again against the
update sites as they are now (locked versions where they still exist, the newest matching ones
otherwise) and writes `mirror/lock.json` and `mirror/DEVIATIONS.txt`; `build.sh` then builds with them
and reports every substituted bundle on `SOURCE DEVIATION:` lines.

## Environment variables of `build.sh`

| Variable | Meaning |
|---|---|
| `MLPS_SLINGSHOT_FORK` | existing checkout instead of upstream + patch (development on the fork) |
| `MLPS_SLINGSHOT_OUT` | output directory (default `slingshot/build`) |
| `MLPS_P2_CACHE` | download cache (default `~/.cache/mlps/p2`) |
| `MLPS_LIB_MIRROR` | directory or ZIP with the jars of the lock file (instead of download) |
| `MLPS_LIB_REPO` | repository with the release `slingshot-lib-<id>` (default `SLINGSHOT_LIB_REPO`; empty: none) |
