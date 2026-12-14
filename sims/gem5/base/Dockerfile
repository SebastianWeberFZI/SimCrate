# mlps/gem5 - gem5 (ARM, gem5.opt + libgem5 + util/tlm) im Container (D65/D68, Runde R7).
#
# Voller util/tlm-Datenpfad (Nutzer-Entscheid 28.07.): die Gem5Rs.fmu misst
# Bedienzeiten ueber das stock-util/tlm-Beispiel (gem5 als Library in einem
# SystemC-Top, CPU-Speicherverkehr laeuft durch den TLM-Transaktor) - derselbe
# SystemC-TLM->FMU-Pfad wie in R6 (DRAMSys). Weil SystemC nur EINE Elaboration
# pro Prozess erlaubt, startet der persistente STDIO-Treiber (mlps-driver.py,
# Orakel-Protokoll wie R6) das SystemC-Binary PRO Zugriffsbatch neu.
#
# LAYER-ORDNUNG = ITERATIONSKOSTEN: gem5.opt (1-3 h) und libgem5/util/tlm
# (~1 h) liegen VORN und werden gecacht; alles MLPS-Eigene (Treiber, Worker,
# Config-Template) liegt HINTEN in COPY/RUN-Layern, die in Sekunden neu bauen.
# ACHTUNG Ueberhitzungs-Lehre 27.07.: keine Parallel-Last waehrend des Builds.
# Feste Release-Version (E23) statt "stable".
FROM docker.io/library/ubuntu:22.04 AS build
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential git m4 scons python3-dev libprotobuf-dev \
        protobuf-compiler libgoogle-perftools-dev ca-certificates \
        cmake gcc-aarch64-linux-gnu \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
ARG GEM5_VERSION=v25.1.0.1
RUN git clone --depth 1 --branch "$GEM5_VERSION" https://github.com/gem5/gem5.git

# --- teuerste, stabilste Layer zuerst -------------------------------------
# 1. gem5.opt (Hello-Smoke + Config-Template-Erzeugung), 1-3 h.
RUN cd gem5 && scons build/ARM/gem5.opt -j"$(nproc)"

# 2. SystemC 2.3.4 (Accellera) - util/tlm braucht 2.3.x als EXTERNE
#    Installation (gem5s eingebauter src/systemc-Kernel ist dafuer nicht
#    gedacht); C++17 passend zum gem5-Build.
RUN git clone --depth 1 --branch 2.3.4 \
        https://github.com/accellera-official/systemc.git \
    && cmake -S systemc -B systemc-build \
         -DCMAKE_INSTALL_PREFIX=/opt/systemc -DCMAKE_CXX_STANDARD=17 \
         -DCMAKE_BUILD_TYPE=Release \
    && cmake --build systemc-build -j"$(nproc)" \
    && cmake --install systemc-build

# 3a. Internen SystemC-Kernel ABSCHALTEN, bevor die Library gebaut wird.
#     WICHTIG (First-Run-Befund 29.07.): sonst (a) zwei SystemC-Kernel neben
#     der externen 2.3.4-Installation und (b) harter Compile-Fehler in den
#     generierten CxxConfig-Wrappern der internen TLM-Bridges ("cannot
#     convert sc_gem5::Gem5ToTlmBridge<512>* to gem5::SimObject*").
#     Befund 2. Anlauf: Kconfig liegt unter src/Kconfig (nicht Repo-Root),
#     und Kconfig-scons IGNORIERT Kommandozeilen-Variablen stillschweigend -
#     deshalb setconfig BEDINGUNGSLOS und als eigener Sekunden-Layer, der
#     vor dem ~1-h-Compile scheitert oder das Ergebnis beweist.
RUN cd gem5 && scons setconfig build/ARM USE_SYSTEMC=n \
    && echo '--- SystemC-Schalter im Variant-Config: ---' \
    && { grep -ri "USE_SYSTEMC" build/ARM/gem5.build/ | head -5; true; }

# 3b. gem5 als Library (CxxConfig, ohne eingebettetes Python) - die
#     Flag-Kombination stammt aus util/tlm/README; ~1 h.
RUN cd gem5 && scons --with-cxx-config --without-python --without-tcmalloc \
        build/ARM/libgem5_opt.so -j"$(nproc)"

# 4. util/tlm-Beispiele bauen (SystemC-Top + TLM-Transaktoren). Befund
#    3. Anlauf: der SConstruct baut SystemC aus gem5s ext/systemc selbst -
#    die Env-Namen/Symlink sind Rueckversicherung, schaden aber nicht.
#    Upstream-Bug im stable-Beispiel (API-Drift): traffic_generator.cc ruft
#    den privaten Ctor gem5::Random(uint32_t) -> vor dem Build auf die
#    globale Instanz random_mt patchen (zudem deterministisch statt
#    time(NULL) - passt zum R5-Determinismus-Gate).
ENV SYSTEMC_HOME=/opt/systemc SC_HOME=/opt/systemc \
    SYSTEMC_INC=/opt/systemc/include SYSTEMC_LIB=/opt/systemc/lib
#    Patch v2 (Befund 4. Anlauf: random_mt ist ebenfalls entfernt):
#    Factory-Muster des Refactors versuchen; die DIAG-Bloecke davor stellen
#    sicher, dass bei erneutem Rot die echte API im Build-Log steht.
RUN cd gem5/util/tlm && ln -sfn /opt/systemc systemc \
    && echo '=== MLPS-DIAG traffic_generator.cc 30-100 ===' \
    && sed -n '30,100p' examples/master_port/traffic_generator.cc \
    && echo '=== MLPS-DIAG random.hh 60-200 ===' \
    && sed -n '60,200p' /src/gem5/src/base/random.hh \
    && echo '=== MLPS-DIAG getExtraData-Aufrufer: ===' \
    && { grep -rn "getExtraData" src examples; true; } \
    && echo '=== MLPS-DIAG Ende ===' \
    && sed -i 's|auto rnd = gem5::Random(time(NULL));|auto _mlpsRnd = gem5::Random::genRandom(); auto \&rnd = *_mlpsRnd; // MLPS-Patch v2: Ctor/random_mt weg (stable-Drift), Factory + deterministisch|' \
         examples/master_port/traffic_generator.cc \
    && grep -n "MLPS-Patch" examples/master_port/traffic_generator.cc \
    && grep -rl "getExtraData" src \
       | xargs -r sed -i 's|pkt->req->getExtraData()|(pkt->req->extraDataValid() ? pkt->req->getExtraData() : 0) /* MLPS-Patch v3: SE-Atomics (LDXR/STXR aus libc-Start) kommen OHNE extraData - upstream-Demos fuhren nie echte SE-Binaries (Befund 14. Anlauf) */|g' \
    && { grep -rn "MLPS-Patch v3" src; true; } \
    && scons -j"$(nproc)"

# --- ab hier billige MLPS-Layer (Sekunden) --------------------------------
# 5. SystemC-Beispiel-Binaries einsammeln (Ablageort variiert je Version);
#    dazu alle im util/tlm-Build entstandenen Shared Libraries (Sammellayer-
#    Muster aus dem R6-Dockerfile), damit die Binaries im Laufzeit-Image
#    ihre Abhaengigkeiten finden.
#    WICHTIG (Befund 11. Anlauf): BEIDE Beispiele bauen ein Binary namens
#    "gem5.sc" - flaches Kopieren ueberschrieb das slave_port- mit dem
#    master_port-Binary ("Master Port transactor was not found!"). Deshalb
#    Ordnername ins Ziel uebernehmen (slave_port-gem5.sc, ...); der Treiber
#    bevorzugt Namen mit "slave" und trifft damit automatisch das richtige.
RUN mkdir -p /out/util-tlm/bin /out/util-tlm/lib \
    && for f in $(find gem5/util/tlm -type f -perm -111 ! -name '*.py' ! -name '*.sh' ! -name '*.so*'); do \
         cp -a "$f" "/out/util-tlm/bin/$(basename "$(dirname "$f")")-$(basename "$f")"; \
       done \
    && { find gem5/util/tlm -name 'lib*.so*' -exec cp -a {} /out/util-tlm/lib/ \; ; true; } \
    && ls -l /out/util-tlm/bin /out/util-tlm/lib

# 6. MLPS-Worker (aarch64, statisch) VOR dem Config-Template: der ELF muss
#    beim Instanziieren real existieren (Loader liest ihn), und zwar unter
#    dem SELBEN Pfad wie im Laufzeit-Image - dann stimmen die Pfade im
#    Template ohne Umschreiben.
#    libc-Header fuer aarch64 fehlen bei --no-install-recommends (Befund
#    6. Anlauf: bits/libc-header-start.h) - BEWUSST als spaeter Extra-Layer
#    nachinstalliert, NICHT im vorderen apt-Layer: der wuerde den gesamten
#    Cache inkl. des 1-3-h-gem5-Builds invalidieren.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libc6-dev-arm64-cross \
    && rm -rf /var/lib/apt/lists/*
COPY harness/worker.c /src/worker.c
#    -nostartfiles (Befunde 15./16. Anlauf): eigener _start OHNE crt0 - die
#    LDXR/STXR-Atomics des libc-Starts triggerten eine getExtraData-
#    Assertion im gem5-Core (LLSC ueber den externen TLM-Pfad). Bewusst
#    NICHT -nostdlib: dessen Minimal-Link erzeugte ein Programm-Header-
#    Layout, das gem5s ELF-Loader ablehnt ("Segment outside the bounds of
#    the image data"); mit Standard-Linkerscript bleibt das Layout das des
#    nachweislich ladbaren ersten Workers.
#    -no-pie/--build-id=none (Befund 17. Anlauf): Kandidaten fuer den
#    "Segment outside the bounds"-Parserfehler; readelf-DIAG + gem5-Parse-
#    Probe machen den Layer beweisfaehig, BEVOR irgendetwas anderes laeuft.
RUN mkdir -p /opt/gem5/util-tlm \
    && aarch64-linux-gnu-gcc -static -no-pie -nostartfiles -Wl,--build-id=none -O2 \
         -o /opt/gem5/util-tlm/worker /src/worker.c \
    && cp /opt/gem5/util-tlm/worker /out/util-tlm/worker \
    && echo '=== MLPS-DIAG readelf -lW worker: ===' \
    && aarch64-linux-gnu-readelf -lW /opt/gem5/util-tlm/worker \
    && ls -l /opt/gem5/util-tlm/worker \
    && printf 'from m5.objects import SEWorkload\nSEWorkload.init_compatible("/opt/gem5/util-tlm/worker")\nprint("MLPS: Worker-ELF parse OK")\n' > /src/elf-probe.py \
    && cd gem5 && ./build/ARM/gem5.opt /src/elf-probe.py

# 7. Config-Template fuer den CxxConfig-Lauf erzeugen - EIGENES Conf-Skript
#    (Befund 5. Anlauf: stock tlm_elastic_slave.py ist Trace-Replay/TraceCPU
#    und panikt ohne inst.gz). mlps-conf.py: TimingSimpleCPU, SE-Workload =
#    Worker, Speicher hinter ExternalSlave "tlm_slave"/"transactor" wie im
#    stock-Conf; nur m5.instantiate (schreibt m5out/config.ini).
#    DIAG davor: Conf-Ordner + registrierte Port-Namen der Beispiel-Quellen,
#    damit bei Rot die Wahrheit im Log steht.
COPY harness/mlps-conf.py /src/mlps-conf.py
RUN cd gem5 \
    && echo '=== MLPS-DIAG util/tlm/conf: ===' && ls -l util/tlm/conf \
    && echo '=== MLPS-DIAG Port-Registrierung (Beispiel-Quellen): ===' \
    && { grep -rn "port_type\|port_data\|registerHandler\|tlm_slave\|transactor" util/tlm/conf util/tlm/examples --include='*.py' --include='*.cc' --include='*.hh' | head -20; true; } \
    && echo '=== MLPS-DIAG stock tlm_slave.py (Referenz Speicher-Muster): ===' \
    && sed -n '1,120p' util/tlm/conf/tlm_slave.py \
    && rm -rf m5out \
    && { ./build/ARM/gem5.opt /src/mlps-conf.py \
         || echo 'MLPS: gem5.opt-Abbruch toleriert - "Cant find port handler tlm_slave" ist hier ERWARTET (Handler existiert nur im SystemC-Binary); config.ini wird VOR der Objektkonstruktion geschrieben (Befund 7. Anlauf).'; } \
    && ls -la m5out \
    && test -f m5out/config.ini \
    && cp m5out/config.ini /out/util-tlm/template.ini \
    && grep -n '^cmd=\|^executable=\|port_type' /out/util-tlm/template.ini

# 7b. BUILD-STAGE-SMOKE (Befund 12. Anlauf): das slave_port-Binary einmal
#     WIRKLICH mit einem 10-Unit-Batch laufen lassen - Config-/Loader-Fehler
#     scheitern damit HIER (eine podman-build-Iteration) statt erst im
#     FMU-Messlauf. Im Build-Stage stimmen die Bibliothekspfade nativ:
#     relative NEEDED-Eintraege loesen ab cwd=util/tlm, libgem5 liegt
#     unter /src/gem5/build/ARM.
RUN cd gem5/util/tlm \
    && mkdir -p m5out \
    && SC=$(ls /out/util-tlm/bin | grep -i slave | head -1) \
    && echo "Smoke-Binary: $SC" \
    && sed -e 's|^cmd=.*|cmd=/opt/gem5/util-tlm/worker 10 64|' \
           -e 's|^executable=.*|executable=/opt/gem5/util-tlm/worker|' \
           /out/util-tlm/template.ini > /tmp/smoke.ini \
    && { "/out/util-tlm/bin/$SC" /tmp/smoke.ini > /tmp/smoke.out 2>&1; true; } \
    && { grep -nE "Exit(ing)? (@|at) tick" /tmp/smoke.out \
         || { echo '=== SMOKE ROT - volle Ausgabe: ==='; cat /tmp/smoke.out; exit 1; }; }

# 9a. E57: gem5 statistics in the util/tlm binary. Since gem5 v21 the statistics of SimObjects live
#     in the statistics::Group tree and no longer in statsList(); the stock stats.cc of
#     util/systemc only dumps statsList(), so m5out/stats-systemc.txt held no values (finding
#     2026-10-23: the E26 observables of the util/tlm path were always empty). tlm-stats.cc/.hh
#     replace that file pair: statsBind() puts every config.ini object below its enclosing object
#     (as _bindStatHierarchy does in a Python run), statsDump() dumps the tree like m5.stats.dump();
#     sim_control.cc calls statsBind() after instantiate(). An incremental scons rebuilds only these
#     files, then the binaries are collected again (as step 5). Statistics only observe: the smoke
#     of step 7b must give the same tick, now with values.
COPY harness/tlm-stats.cc /src/gem5/util/systemc/gem5_within_systemc/stats.cc
COPY harness/tlm-stats.hh /src/gem5/util/systemc/gem5_within_systemc/stats.hh
RUN cd gem5/util/tlm \
    && sed -i 's|config_manager->instantiate();|config_manager->instantiate(); CxxConfig::statsBind(config_manager->objectsByName); /* MLPS-Patch v4 (E57): statistics tree */|' \
         src/sim_control.cc \
    && grep -n "MLPS-Patch v4" src/sim_control.cc \
    && scons -j"$(nproc)" \
    && cd /src \
    && for f in $(find gem5/util/tlm -type f -perm -111 ! -name '*.py' ! -name '*.sh' ! -name '*.so*'); do \
         cp -a "$f" "/out/util-tlm/bin/$(basename "$(dirname "$f")")-$(basename "$f")"; \
       done \
    && { find gem5/util/tlm -name 'lib*.so*' -exec cp -a {} /out/util-tlm/lib/ \; ; true; } \
    && cd gem5/util/tlm && rm -rf m5out && mkdir -p m5out \
    && SC=$(ls /out/util-tlm/bin | grep -i slave | head -1) \
    && { "/out/util-tlm/bin/$SC" /tmp/smoke.ini > /tmp/smoke-stats.out 2>&1; true; } \
    && echo '=== MLPS-DIAG statistics tree (E57): ===' \
    && wc -l m5out/stats-systemc.txt && grep -cE '^system\.' m5out/stats-systemc.txt \
    && grep -E '^(simInsts|simTicks|system\.cpu\.numCycles) ' m5out/stats-systemc.txt \
    && grep -hE "Exit(ing)? (@|at) tick" /tmp/smoke.out > /tmp/tick-before \
    && grep -hE "Exit(ing)? (@|at) tick" /tmp/smoke-stats.out > /tmp/tick-after \
    && { cmp /tmp/tick-before /tmp/tick-after || { echo 'tick changed by the statistics patch:'; cat /tmp/tick-before /tmp/tick-after /tmp/smoke-stats.out; exit 1; }; } \
    && for s in simInsts system.cpu.numCycles; do \
         grep -q "^$s " m5out/stats-systemc.txt || { echo "no statistic $s"; cat /tmp/smoke-stats.out; exit 1; }; \
       done

# 9. LR4 (E55): caches and working sets - as NEW layers at the end of the build stage, so
#    that all layers above (the gem5 build of 1-3 h, worker, template.ini) stay cached and
#    template.ini and worker stay byte-identical. worker-ws wraps its accesses at a working
#    set (argv[3]); template-caches.ini puts L1I/L1D/L2 between the CPU and the memory bus
#    (mlps-conf-caches.py). The smoke runs a 1000-unit batch without and with working sets of
#    4 KiB to 1 MiB, and 20000 units (1.25 MiB, beyond the L2: dirty L2 evictions through the
#    transactor) with and without a working set, and checks each cache statistic the driver reads;
#    "worker-ws 1000 64 4096" is the calibration batch of template-caches.ini (simhost.yaml).
#    E57: the ticks and the number of statistics of every variant also go to
#    /opt/gem5/util-tlm/smoke-caches.txt (the build log is overwritten by the next build).
COPY harness/worker-ws.c /src/worker-ws.c
COPY harness/mlps-conf-caches.py /src/mlps-conf-caches.py
RUN aarch64-linux-gnu-gcc -static -no-pie -nostartfiles -Wl,--build-id=none -O2 -ffp-contract=off \
         -o /out/util-tlm/worker-ws /src/worker-ws.c \
    && mkdir -p /opt/gem5/util-tlm && cp /out/util-tlm/worker-ws /opt/gem5/util-tlm/worker-ws \
    && cd gem5 && rm -rf m5out \
    && { ./build/ARM/gem5.opt /src/mlps-conf-caches.py \
         || echo 'MLPS: gem5.opt end tolerated - "Cant find port handler tlm_slave" is EXPECTED here (see step 7).'; } \
    && test -f m5out/config.ini \
    && cp m5out/config.ini /out/util-tlm/template-caches.ini \
    && grep -n '^\[system.l2cache\]\|^\[system.cpu.dcache\]\|^cmd=' /out/util-tlm/template-caches.ini \
    && cd util/tlm && SC=$(ls /out/util-tlm/bin | grep -i slave | head -1) \
    && : > /out/util-tlm/smoke-caches.txt \
    && for variant in "worker 1000 64" "worker-ws 1000 64 4096" "worker-ws 1000 64 16384" "worker-ws 1000 64 65536" \
                      "worker-ws 1000 64 1048576" "worker-ws 20000 64 131072" "worker 20000 64"; do \
         set -- $variant; rm -rf m5out && mkdir -p m5out; \
         sed -e "s|^cmd=.*|cmd=/opt/gem5/util-tlm/$1 $2 $3 ${4:-}|" \
             -e "s|^executable=.*|executable=/opt/gem5/util-tlm/$1|" \
             /out/util-tlm/template-caches.ini > /tmp/smoke-caches.ini; \
         { "/out/util-tlm/bin/$SC" /tmp/smoke-caches.ini > /tmp/smoke-caches.out 2>&1; true; }; \
         echo "=== MLPS-DIAG caches: $variant ==="; \
         grep -hE "Exit(ing)? (@|at) tick" /tmp/smoke-caches.out || { cat /tmp/smoke-caches.out; exit 1; }; \
         for s in simInsts system.cpu.dcache.overallMissRate::total system.l2cache.overallMisses::total \
                  system.l2cache.overallAccesses::total; do \
           grep -h "^$s " m5out/stats*.txt | tail -1 | grep . || { echo "no statistic $s"; ls -l m5out; exit 1; }; \
         done; \
         printf '%s ticks=%s statistics=%s\n' "$variant" \
           "$(sed -n 's/.*Exit at tick \([0-9]*\).*/\1/p' /tmp/smoke-caches.out | head -n 1)" \
           "$(grep -cvE '^(-|$)' m5out/stats-systemc.txt)" >> /out/util-tlm/smoke-caches.txt; \
       done \
    && echo '=== MLPS-DIAG smoke-caches.txt: ===' && cat /out/util-tlm/smoke-caches.txt

# --- Laufzeit-Image -------------------------------------------------------
FROM docker.io/library/ubuntu:22.04
# libpython3.10: gem5.opt bettet den Python-Interpreter ein (Befund 8. Anlauf:
# "error while loading shared libraries: libpython3.10.so.1.0").
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 libpython3.10 libprotobuf23 libgoogle-perftools4 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/gem5/build/ARM/gem5.opt /opt/gem5/gem5.opt
COPY --from=build /src/gem5/build/ARM/libgem5_opt.so /opt/gem5/lib/libgem5_opt.so
COPY --from=build /opt/systemc/lib /opt/systemc/lib
COPY --from=build /src/gem5/configs /opt/gem5/configs
# Hello-Smoke-Assets (R7-Schritt 20). KEIN se.py-Symlink mehr: der brach die
# relative Modulaufloesung des Skripts ("No module named 'common'", Befund
# 9. Anlauf) - der Smoke ruft direkt configs/deprecated/example/se.py auf.
COPY --from=build /src/gem5/tests/test-progs/hello /opt/gem5/tests/test-progs/hello
# util/tlm-Kopplung (R7-Schritt 30 prueft /opt/gem5/util-tlm) + MLPS-Treiber.
COPY --from=build /out/util-tlm /opt/gem5/util-tlm
COPY harness/mlps-driver.py /opt/gem5/mlps/mlps-driver.py
# Kompat-Symlink: falls gem5.sc libgem5_opt.so mit ABSOLUTEM Build-Pfad
# referenziert (NEEDED mit Slash umgeht LD_LIBRARY_PATH, s. Treiber-Shim).
RUN mkdir -p /src/gem5/build/ARM \
    && ln -s /opt/gem5/lib/libgem5_opt.so /src/gem5/build/ARM/libgem5_opt.so
ENV LD_LIBRARY_PATH=/opt/gem5/lib:/opt/gem5/util-tlm/lib:/opt/systemc/lib:/opt/systemc/lib-linux64
WORKDIR /opt/gem5
ENTRYPOINT ["/opt/gem5/gem5.opt"]
# Smoke:   docker run --rm mlps/gem5 configs/examples/se.py -c tests/test-progs/hello/bin/arm/linux/hello
# Treiber: docker run --rm -i --entrypoint python3 mlps/gem5 /opt/gem5/mlps/mlps-driver.py
