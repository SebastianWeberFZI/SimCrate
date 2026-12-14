#!/usr/bin/env python3
# -*- coding: ascii -*-
"""mlps-driver - persistenter STDIO-Orakel-Treiber fuer gem5/util-tlm (R7, D68).

Spricht dasselbe zeilenbasierte Protokoll wie der DRAMSys-Harness (R6):

    beim Start:         MLPS-GEM5-HARNESS 1 READY <template.ini>
    PING             -> PONG
    SIM <n> [stride] -> TIME <ps>
    SIM <n> <stride> <ws> -> TIME <ps>          (E55: Working Set in Bytes, worker-ws)
    STATS            -> STATS <name>=<wert> ...   (E26)
    QUIT / EOF       -> Ende

LR4 (E55): MLPS_GEM5_TEMPLATE darf ein blosser Dateiname unter util-tlm sein
(template-caches.ini: L1I/L1D/L2); mit dritter SIM-Zahl laeuft worker-ws, dessen
Zugriffe am Working Set statt am 4-MiB-Feld umbrechen. Ohne beides bleibt alles
wie vorher (gleiche Kommandozeile, gleiches Template, gleiche Ticks).

Zustandsgroessen (E26): Nach jedem Batch liest der Treiber die gem5-Statistik
(m5out/stats.txt bzw. stats-systemc.txt) und meldet sie mit STATS: jede
skalare Groesse als stat.<name> (ohne host*-Groessen, die von der Wanduhr
abhaengen), dazu batch.* (Instruktionen, Zyklen, IPC, Ticks) und total.*
(Summen seit Start des Treibers). Fehlt eine Groesse, steht dort NaN.

Warum ein Treiber statt eines persistenten SystemC-Harness: SystemC erlaubt
nur EINE Elaboration pro Prozess. Der Treiber bleibt deshalb persistent auf
stdio (der Java-Child sieht exakt das R6-Muster) und startet PRO Batch das
stock-util/tlm-Beispielbinary neu: gem5 (Library, CxxConfig) fuehrt den
demand-skalierten Worker im SE-Modus aus, der Speicherverkehr laeuft durch
den TLM-Transaktor in die SystemC-Seite - voller util/tlm-Datenpfad.

Zeitquelle: gem5 rechnet mit 1-ps-Ticks; "Exiting @ tick <n>" ist damit
direkt die simulierte Zeit in ps. Fallback: simSeconds aus m5out/stats.txt.

Determinismus: identisches Binary + identische Config => identische Ticks;
der Treiber schreibt je Batch eine frische Config aus dem Template (nur die
Workload-Zeilen wechseln deterministisch mit n/stride).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile

UTIL = os.environ.get("MLPS_GEM5_UTIL", "/opt/gem5/util-tlm")
TEMPLATE = os.environ.get("MLPS_GEM5_TEMPLATE") or os.path.join(UTIL, "template.ini")
if "/" not in TEMPLATE:  # E55: Laufoption als blosser Dateiname (template-caches.ini)
    TEMPLATE = os.path.join(UTIL, TEMPLATE)
WORKER = os.environ.get("MLPS_GEM5_WORKER", os.path.join(UTIL, "worker"))
WORKER_WS = os.environ.get("MLPS_GEM5_WORKER_WS", os.path.join(UTIL, "worker-ws"))
BATCH_TIMEOUT = float(os.environ.get("MLPS_GEM5_BATCH_TIMEOUT", "600"))

# Beide Formate: gem5.opt druckt "Exiting @ tick N", das slave_port-Beispiel
# "Exit at tick N, cause: ..." (Befund 19. Anlauf).
TICK_RE = re.compile(r"Exit(?:ing)? (?:@|at) tick (\d+)")
SIMSECONDS_RE = re.compile(r"^simSeconds\s+([0-9.eE+-]+)", re.M)
STATS_BEGIN = "Begin Simulation Statistics"
STATS_FILES = ("stats-systemc.txt", "stats.txt")

# E26: Statistik des letzten Batches und Summen (E55: dazu L2-Fehlzugriffe und -Zugriffe)
LAST = {}
TOTAL = {"batches": 0.0, "insts": 0.0, "ops": 0.0, "cycles": 0.0, "ticks": 0.0,
         "l2Misses": float("nan"), "l2Accesses": float("nan")}  # NaN, bis ein Batch einen L2 hat

# E55: Cache-Statistik der Vorlage mit Caches (mlps-conf-caches.py: system.cpu.dcache,
# system.l2cache); ohne Caches fehlen die Groessen und die abgeleiteten stehen auf NaN
L1D_MISSRATE = ("system.cpu.dcache.overallMissRate::total",)
L2_MISSES = ("system.l2cache.overallMisses::total",)
L2_ACCESSES = ("system.l2cache.overallAccesses::total",)


def say(line):
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def find_sc_binary():
    forced = os.environ.get("MLPS_GEM5_SC_BIN")
    if forced:
        return forced
    bindir = os.path.join(UTIL, "bin")
    cands = sorted(
        f for f in os.listdir(bindir)
        if os.access(os.path.join(bindir, f), os.X_OK)
        and not os.path.isdir(os.path.join(bindir, f))
        and f not in ("worker",)
    )
    if not cands:
        raise RuntimeError("kein SystemC-Beispielbinary unter " + bindir)
    for f in cands:  # slave-Beispiel bevorzugen (gem5-CPU -> SystemC-Memory)
        if "slave" in f.lower():
            return os.path.join(bindir, f)
    return os.path.join(bindir, cands[0])


def write_config(dst, units, stride, ws=0):
    """Template kopieren, Workload-Zeilen auf den Worker + Argumente setzen
    (E55: mit Working Set worker-ws und dritte Zahl)."""
    worker = WORKER_WS if ws > 0 else WORKER
    cmdline = "%s %d %d" % (worker, units, stride)
    if ws > 0:
        cmdline += " %d" % ws
    replaced = {"cmd": False, "executable": False}
    with open(TEMPLATE) as src, open(dst, "w") as out:
        for line in src:
            if line.startswith("cmd="):
                out.write("cmd=%s\n" % cmdline)
                replaced["cmd"] = True
            elif line.startswith("executable="):
                out.write("executable=%s\n" % worker)
                replaced["executable"] = True
            else:
                out.write(line)
    if not replaced["cmd"]:
        raise RuntimeError("Template ohne cmd=-Zeile: " + TEMPLATE)


def parse_ps(stdout, stderr, workdir):
    ticks = TICK_RE.findall(stdout) or TICK_RE.findall(stderr)
    if ticks:
        return int(ticks[-1])  # letzter Exit-Eintrag = Workload-Ende
    stats = os.path.join(workdir, "m5out", "stats.txt")
    if os.path.isfile(stats):
        with open(stats) as f:
            m = SIMSECONDS_RE.search(f.read())
        if m:
            return int(round(float(m.group(1)) * 1e12))
    return None


def parse_stats_text(text):
    """E26: skalare Groessen des LETZTEN Statistik-Blocks einer gem5-Textstatistik.

    Zeilen haben die Form ``name  wert  [weitere Spalten]  # Beschreibung``; Verteilungen
    liefern je Bucket eine eigene Zeile (``name::bucket``) und bleiben so erhalten.
    host*-Groessen haengen von der Wanduhr ab und fallen weg (Bytegleichheit).
    """
    blocks = text.split(STATS_BEGIN)
    body = blocks[-1] if len(blocks) > 1 else text
    out = {}
    for line in body.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[0]
        if name.startswith("host") or "=" in name:
            continue
        try:
            value = float(parts[1])
        except ValueError:
            continue
        out[name] = value
    return out


def read_stats(workdir):
    """E26: Statistik eines Batches aus m5out/ (beide Dateinamen, spaetere gewinnt)."""
    stats = {}
    for name in STATS_FILES:
        path = os.path.join(workdir, "m5out", name)
        if os.path.isfile(path):
            with open(path) as f:
                stats.update(parse_stats_text(f.read()))
    return stats


def _first(stats, *names):
    for n in names:
        if n in stats:
            return stats[n]
    return float("nan")


def note_batch(stats, ps):
    """E26: letzte Statistik merken, abgeleitete Groessen und Summen bilden."""
    insts = _first(stats, "simInsts", "system.cpu.committedInsts", "system.cpu.numInsts")
    ops = _first(stats, "simOps", "system.cpu.committedOps", "system.cpu.numOps")
    cycles = _first(stats, "system.cpu.numCycles")
    l2_misses = _first(stats, *L2_MISSES)
    l2_accesses = _first(stats, *L2_ACCESSES)
    nan = float("nan")
    batch = {
        "batch.ticks": float(ps),
        "batch.insts": insts,
        "batch.ops": ops,
        "batch.cycles": cycles,
        "batch.ipc": insts / cycles if cycles == cycles and cycles > 0 else nan,
        "batch.cpi": cycles / insts if insts == insts and insts > 0 else nan,
        "batch.statCount": float(len(stats)),
        # E55: Cache-Verhalten des Batches (NaN ohne Caches)
        "batch.l1dMissRate": _first(stats, *L1D_MISSRATE),
        "batch.l2Misses": l2_misses,
        "batch.l2MissRate": l2_misses / l2_accesses if l2_accesses == l2_accesses and l2_accesses > 0 else nan,
        "batch.l2Mpki": 1000.0 * l2_misses / insts if l2_misses == l2_misses and insts == insts and insts > 0
        else nan,
    }
    TOTAL["batches"] += 1.0
    TOTAL["ticks"] += float(ps)
    for key, value in (("insts", insts), ("ops", ops), ("cycles", cycles), ("l2Misses", l2_misses),
                       ("l2Accesses", l2_accesses)):
        if value == value:  # nicht NaN
            TOTAL[key] = value if TOTAL[key] != TOTAL[key] else TOTAL[key] + value
    LAST.clear()
    LAST.update(batch)
    LAST.update({"stat." + k: v for k, v in stats.items()})


STATS_WARNED = []


def observe_batch(workdir, ps):
    """E26: Statistik lesen; ein Fehler dabei laesst den Batch gelten (Beobachtung
    beeinflusst die Simulation nicht) - einmal melden, dann ohne stat.*-Groessen."""
    try:
        stats = read_stats(workdir)
    except Exception as e:  # noqa: BLE001 - Beobachtung, nie den Batch scheitern lassen
        if not STATS_WARNED:
            STATS_WARNED.append(e)
            sys.stderr.write("[mlps-driver] MLPS-Observables: Statistik nicht lesbar, Batch gilt: %s\n" % e)
            sys.stderr.flush()
        stats = {}
    note_batch(stats, ps)


def stats_line():
    """E26: Antwort auf STATS."""
    nan = float("nan")
    out = {"batch.ticks": nan, "batch.insts": nan, "batch.ops": nan, "batch.cycles": nan,
           "batch.ipc": nan, "batch.cpi": nan, "batch.statCount": nan,
           "batch.l1dMissRate": nan, "batch.l2Misses": nan, "batch.l2MissRate": nan, "batch.l2Mpki": nan}
    out.update(LAST)
    out.update({"total." + k: v for k, v in TOTAL.items()})
    ticks, cycles, insts = TOTAL["ticks"], TOTAL["cycles"], TOTAL["insts"]
    out["total.ipc"] = insts / cycles if cycles > 0 else nan
    out["total.seconds"] = ticks * 1e-12
    l2m, l2a = TOTAL["l2Misses"], TOTAL["l2Accesses"]   # E55
    out["total.l2MissRate"] = l2m / l2a if l2a > 0 else nan
    out["total.l2Mpki"] = 1000.0 * l2m / insts if l2a > 0 and insts > 0 else nan
    return "STATS" + "".join(" %s=%s" % (k, _num(v)) for k, v in sorted(out.items()))


def _num(v):
    if v != v:
        return "NaN"
    if v in (float("inf"), float("-inf")):
        return "Infinity" if v > 0 else "-Infinity"
    return repr(float(v))


def simulate(sc_bin, units, stride, ws=0):
    if ws > 0 and not os.path.isfile(WORKER_WS):  # E55: kein stilles Ignorieren des Working Sets
        raise RuntimeError("worker-ws fehlt (%s): Basis-Image vor E55?" % WORKER_WS)
    workdir = tempfile.mkdtemp(prefix="mlps-gem5-")
    try:
        # Loader-Shim (Befund 10. Anlauf): gem5.sc traegt RELATIVE
        # NEEDED-Eintraege ("build/systemc/libsystemc.so"); enthaelt ein
        # NEEDED einen Slash, ignoriert der Loader LD_LIBRARY_PATH und
        # loest woertlich gegen das CWD auf -> alle eingesammelten Libs
        # unter <workdir>/build/systemc/ verlinken.
        shim = os.path.join(workdir, "build", "systemc")
        os.makedirs(shim, exist_ok=True)
        libdir = os.path.join(UTIL, "lib")
        if os.path.isdir(libdir):
            for lib in os.listdir(libdir):
                os.symlink(os.path.join(libdir, lib), os.path.join(shim, lib))
        # m5out/ anlegen: das Beispiel schreibt am Ende stats-systemc.txt
        # dorthin und panikt sonst NACH gelaufener Simulation (Befund 19.).
        os.makedirs(os.path.join(workdir, "m5out"), exist_ok=True)
        ini = os.path.join(workdir, "config.ini")
        write_config(ini, units, stride, ws)
        proc = subprocess.run(
            [sc_bin, ini], cwd=workdir, timeout=BATCH_TIMEOUT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        ps = parse_ps(proc.stdout, proc.stderr, workdir)
        if ps is not None:
            observe_batch(workdir, ps)   # E26: vor dem Aufraeumen
        if ps is None:
            # Volle Ausgabe auf stderr (landet im recentIo-Ring des Java-Child
            # und damit in dessen Diagnose-Dump) + grosszuegiger ERR-Auszug.
            for tag, text in (("out", proc.stdout), ("err", proc.stderr)):
                for line in text.strip().splitlines()[-80:]:
                    sys.stderr.write("[gem5.sc %s] %s\n" % (tag, line))
            sys.stderr.flush()
            tail = (proc.stdout + "\n" + proc.stderr).strip().splitlines()[-40:]
            raise RuntimeError(
                "keine Zeit gefunden (exit=%d): %s" % (proc.returncode, " | ".join(tail))
            )
        return ps
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main():
    try:
        sc_bin = find_sc_binary()
        for path, name in ((TEMPLATE, "Template"), (WORKER, "Worker")):  # worker-ws: erst beim ersten SIM mit Working Set
            if not os.path.isfile(path):
                raise RuntimeError("%s fehlt: %s" % (name, path))
    except Exception as e:  # noqa: BLE001 - Startfehler als Protokollzeile melden
        say("ERR Init fehlgeschlagen: %s" % e)
        return 1
    say("MLPS-GEM5-HARNESS 1 READY " + TEMPLATE)
    sys.stderr.write("[mlps-driver] SystemC-Binary: %s\n" % sc_bin)

    for line in sys.stdin:
        parts = line.split()
        if not parts:
            continue
        cmd = parts[0]
        if cmd == "PING":
            say("PONG")
        elif cmd == "QUIT":
            break
        elif cmd == "STATS":
            say(stats_line())
        elif cmd == "SIM":
            try:
                units = int(parts[1])
                stride = int(parts[2]) if len(parts) > 2 else 64
                ws = int(parts[3]) if len(parts) > 3 else 0  # E55: Working Set
                if units <= 0:
                    raise ValueError("n muss > 0 sein")
                if ws < 0:
                    raise ValueError("Working Set muss >= 0 sein")
                say("TIME %d" % simulate(sc_bin, units, stride or 64, ws))
            except Exception as e:  # noqa: BLE001 - je Batch melden, weiterlaufen
                say("ERR SIM fehlgeschlagen: %s" % str(e).replace("\n", " ")[:2000])
        else:
            say("ERR unbekanntes Kommando: " + cmd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
