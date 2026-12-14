#!/bin/sh
# Build Slingshot without Eclipse (E12, E62): upstream Slingshot at a pinned commit plus the
# standalone changes as a patch (patches/standalone.patch), p2 bundles from the lock file
# (SHA-256 checked), compiled with ECJ. No Tycho, no Maven.
#
#   slingshot/build.sh            -> slingshot/build/{lib,mlps}/*.jar + classpath.txt
#
# Environment (all optional):
#   MLPS_SLINGSHOT_FORK  existing Slingshot checkout instead of upstream + patch (development)
#   MLPS_SLINGSHOT_OUT   output directory (default slingshot/build)
#   MLPS_P2_CACHE        download cache (default ~/.cache/mlps/p2)
#   MLPS_LIB_MIRROR      directory or ZIP with the jars of the lock file
#                        (default: slingshot/mirror/ if it holds jars, or slingshot/mirror/slingshot-lib-<id>.zip)
#   MLPS_LIB_REPO        GitHub repository whose release slingshot-lib-<id> holds the jars
#                        (gh CLI; default SLINGSHOT_LIB_REPO from fork.env; empty: no release download)
#
# Third-party sources: upstream Slingshot on GitHub and the update sites named in lock.json.
# None of them is copied into this repository. The Palladio nightly update site keeps only
# recent builds, so pinned jars disappear over time. A source that cannot be fetched or does
# not match its checksum is reported on lines starting with "SOURCE PROBLEM:" together with
# what can be done, and the build stops; it never takes another version silently. A lock file
# with substituted bundles (slingshot/mirror/lock.json, written by "p2resolve.py substitute")
# is used only when it is present, and every such build says so on "SOURCE DEVIATION:" lines.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$HERE")
SLINGSHOT_LIB_REPO=
. "$HERE/fork.env"
OUT=${MLPS_SLINGSHOT_OUT:-$HERE/build}
CACHE=${MLPS_P2_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/mlps/p2}
LOCK=$HERE/lock.json
LOCK_ID=$(sha256sum "$LOCK" | cut -c1-12)
LIB_REPO=${MLPS_LIB_REPO-$SLINGSHOT_LIB_REPO}

say() { printf '== %s\n' "$*"; }
problem() { for l in "$@"; do printf 'SOURCE PROBLEM: %s\n' "$l" >&2; done; }
deviation() { for l in "$@"; do printf 'SOURCE DEVIATION: %s\n' "$l" >&2; done; }
mkdir -p "$OUT" "$CACHE"

# --- 1. Slingshot sources --------------------------------------------------------
if [ -n "${MLPS_SLINGSHOT_FORK:-}" ]; then
  FORK=$MLPS_SLINGSHOT_FORK
  say "Slingshot: existing checkout $FORK ($(git -C "$FORK" rev-parse --short HEAD 2>/dev/null || echo '?'))"
elif [ -n "${SLINGSHOT_PATCH:-}" ]; then
  FORK=$OUT/src/slingshot
  STAMP=$OUT/src/slingshot.tree
  if [ "$(cat "$STAMP" 2>/dev/null || true)" != "$SLINGSHOT_TREE" ] || [ ! -d "$FORK/bundles" ]; then
    say "Slingshot: $SLINGSHOT_UPSTREAM_URL @ $SLINGSHOT_UPSTREAM_COMMIT + $SLINGSHOT_PATCH"
    rm -rf "${OUT:?}/src/slingshot" "$STAMP"
    mkdir -p "$FORK"
    git -C "$FORK" init -q
    if ! git -C "$FORK" fetch -q --depth 1 "$SLINGSHOT_UPSTREAM_URL" "$SLINGSHOT_UPSTREAM_COMMIT"; then
      problem "upstream Slingshot could not be fetched: git fetch $SLINGSHOT_UPSTREAM_URL $SLINGSHOT_UPSTREAM_COMMIT failed." \
        "Check the network access to GitHub. If the repository or the commit is gone, a checkout of that" \
        "commit from elsewhere can be given with MLPS_SLINGSHOT_FORK=<directory> after applying $SLINGSHOT_PATCH;" \
        "the build checks the resulting tree ($SLINGSHOT_TREE) either way."
      exit 3
    fi
    git -C "$FORK" -c advice.detachedHead=false checkout -q FETCH_HEAD
    if ! git -C "$FORK" apply --index --whitespace=nowarn "$HERE/$SLINGSHOT_PATCH"; then
      problem "$SLINGSHOT_PATCH does not apply to upstream Slingshot @ $SLINGSHOT_UPSTREAM_COMMIT."
      exit 3
    fi
    tree=$(git -C "$FORK" write-tree)
    if [ "$tree" != "$SLINGSHOT_TREE" ]; then
      problem "upstream Slingshot @ $SLINGSHOT_UPSTREAM_COMMIT + $SLINGSHOT_PATCH gives the tree $tree," \
        "expected $SLINGSHOT_TREE: the fetched sources differ from the measured ones."
      exit 3
    fi
    echo "$tree" > "$STAMP"
    say "Slingshot: tree $tree as expected"
  else
    say "Slingshot: present (tree $SLINGSHOT_TREE)"
  fi
else
  FORK=$OUT/src/slingshot
  if [ "$(git -C "$FORK" rev-parse HEAD 2>/dev/null || true)" != "$SLINGSHOT_FORK_COMMIT" ]; then
    say "Slingshot: $SLINGSHOT_FORK_URL @ $SLINGSHOT_FORK_COMMIT"
    rm -rf "${OUT:?}/src/slingshot"
    mkdir -p "$FORK"
    git -C "$FORK" init -q
    git -C "$FORK" fetch -q --depth 1 "$SLINGSHOT_FORK_URL" "$SLINGSHOT_FORK_COMMIT"
    git -C "$FORK" -c advice.detachedHead=false checkout -q FETCH_HEAD
  else
    say "Slingshot: present @ $SLINGSHOT_FORK_COMMIT"
  fi
fi

# --- 2. Bundles of the lock file -----------------------------------------------------
P2="python3 $ROOT/tools/p2/p2resolve.py"
MIRROR=${MLPS_LIB_MIRROR:-}
use_mirror() { # $1 directory or ZIP -> MIRROR (directory)
  case "$1" in
    *.zip)
      MIRROR=${1%.zip}
      if [ ! -d "$MIRROR" ]; then mkdir -p "$MIRROR" && (cd "$MIRROR" && python3 -m zipfile -e "$1" .); fi ;;
    *) MIRROR=$1 ;;
  esac
}
if [ -n "$MIRROR" ]; then
  use_mirror "$MIRROR"
elif ls "$HERE"/mirror/*.jar >/dev/null 2>&1; then
  MIRROR=$HERE/mirror
elif [ -f "$HERE/mirror/slingshot-lib-$LOCK_ID.zip" ]; then
  use_mirror "$HERE/mirror/slingshot-lib-$LOCK_ID.zip"
fi
# substituted bundles: only from a lock file next to the jars that differs from lock.json
if [ -n "$MIRROR" ] && [ -f "$MIRROR/lock.json" ] && ! cmp -s "$MIRROR/lock.json" "$LOCK"; then
  LOCK=$MIRROR/lock.json
  deviation "built with the substituted bundles of $LOCK instead of slingshot/lock.json" \
    "(p2resolve.py substitute; list in $MIRROR/DEVIATIONS.txt). Results may differ from the measured ones."
  if [ -f "$MIRROR/DEVIATIONS.txt" ]; then sed 's/^/SOURCE DEVIATION:   /' "$MIRROR/DEVIATIONS.txt" >&2; fi
fi
say "Bundles: $LOCK ($LOCK_ID)${MIRROR:+, mirror $MIRROR}"
fetch_lib() { # -> 0 if all jars are there; MISSING/mismatch lines in $OUT/fetch.err
  if [ -n "$MIRROR" ]; then set -- --from "$MIRROR"; else set --; fi
  $P2 fetch --lock "$LOCK" --dest "$OUT/lib" --cache "$CACHE" "$@" 2> "$OUT/fetch.err"
}
ok=0
fetch_lib && ok=1
if [ $ok = 0 ] && [ -z "$MIRROR" ] && [ -n "$LIB_REPO" ] && command -v gh >/dev/null 2>&1; then
  say "Mirror: release slingshot-lib-$LOCK_ID ($LIB_REPO)"
  if gh release download "slingshot-lib-$LOCK_ID" -R "$LIB_REPO" -p "slingshot-lib-$LOCK_ID.zip" -D "$CACHE" --clobber; then
    use_mirror "$CACHE/slingshot-lib-$LOCK_ID.zip"
    fetch_lib && ok=1
  fi
fi
if [ $ok = 0 ]; then
  n=$(grep -c '^MISSING' "$OUT/fetch.err" || true)
  problem "$n jar(s) of $(basename "$LOCK") cannot be downloaded (or do not match their SHA-256):"
  sed 's/^/SOURCE PROBLEM:   /' "$OUT/fetch.err" >&2
  problem "The pinned versions come from the update sites in the lock file. The Palladio nightly" \
    "update site keeps only recent builds, so older versions disappear. What can be done:" \
    "  1. put the jars of the lock file (each is checked by its SHA-256) into slingshot/mirror/," \
    "     e.g. from an archived copy of the update site, and build again;" \
    "  2. or build with the newest versions that are still published: python3 tools/p2/p2resolve.py" \
    "     substitute (replicate.sh --substitute-bundles does this). The build then reports every" \
    "     substituted bundle, and results may differ from the measured ones."
  exit 3
fi
if [ -s "$OUT/fetch.err" ]; then cat "$OUT/fetch.err" >&2; fi
rm -f "$OUT/fetch.err"

# --- 3. Compile ---------------------------------------------------------------------
ECJ=$(ls "$OUT"/lib/org.eclipse.jdt.core.compiler.batch_*.jar | head -n 1)
CLS=$OUT/classes
rm -rf "${OUT:?}/classes" "${OUT:?}/mlps" "${OUT:?}/stage"
mkdir -p "$CLS" "$OUT/mlps"

# Slingshot bundles without UI; spd.adjustment needs the QVTo transformations, which are
# on no reachable update site (D17) - the compat module takes over its binding.
BUNDLES=$(cd "$FORK/bundles" && ls -d org.palladiosimulator.analyzer.slingshot.* \
  | grep -v '\.ui$' | grep -v 'behavior\.spd\.adjustment$')
SOURCES=$OUT/sources.txt
: > "$SOURCES"
for b in $BUNDLES; do
  if [ -d "$FORK/bundles/$b/src" ]; then find "$FORK/bundles/$b/src" -name '*.java' >> "$SOURCES"; fi
done
find "$HERE/compat/src" -name '*.java' >> "$SOURCES"

EMBEDDED=$(cd "$FORK/bundles" && for b in $BUNDLES; do find "$b" -path '*/lib/*.jar'; done | sed "s#^#$FORK/bundles/#" | tr '\n' ':')
CP=$(ls "$OUT"/lib/*.jar | tr '\n' ':')$EMBEDDED
say "ECJ: $(wc -l < "$SOURCES") source files"
java -cp "$ECJ" org.eclipse.jdt.internal.compiler.batch.Main --release 21 -nowarn -proc:none \
  -encoding UTF-8 -d "$CLS" -cp "$CP" "@$SOURCES"

# One jar per bundle: classes of its own sources, MANIFEST, plugin.xml, resources.
package() { # $1 bundle directory, $2 jar name
  d=$OUT/stage/$2
  mkdir -p "$d"
  (cd "$1/src" && find . -name '*.java') | while read -r f; do
    rel=${f#./}; base=${rel%.java}
    mkdir -p "$d/$(dirname "$rel")"
    for c in "$CLS/$base.class" "$CLS/$base"\$*.class; do
      if [ -f "$c" ]; then cp "$c" "$d/$(dirname "$rel")/"; fi
    done
  done
  (cd "$1/src" && find . -type f ! -name '*.java' -exec cp --parents {} "$d/" \;)
  if [ -f "$1/plugin.xml" ]; then cp "$1/plugin.xml" "$d/"; fi
  if [ -d "$1/schema" ]; then cp -r "$1/schema" "$d/"; fi
  jar --create --file "$OUT/mlps/$2.jar" --manifest "$1/META-INF/MANIFEST.MF" -C "$d" .
}
for b in $BUNDLES; do
  [ -d "$FORK/bundles/$b/src" ] || continue
  package "$FORK/bundles/$b" "$b"
  for l in $(find "$FORK/bundles/$b" -path '*/lib/*.jar'); do cp "$l" "$OUT/mlps/${b}__$(basename "$l")"; done
done
package "$HERE/compat" de.fzi.mlps.compat.semanticspd
rm -rf "${OUT:?}/stage"

# Class path: own jars first, then the bundles of the lock file (sorted - the order of the
# registrations does not change the results, see E12).
{ ls "$OUT"/mlps/*.jar; ls "$OUT"/lib/*.jar; } > "$OUT/classpath.txt"
say "done: $(ls "$OUT"/mlps | wc -l) own jars, $(ls "$OUT"/lib | wc -l) libraries -> $OUT/classpath.txt"
