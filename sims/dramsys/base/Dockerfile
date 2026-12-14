# mlps/dramsys - DRAMSys (SystemC-TLM-2.0) im Container (D65, Runde R6).
#
# Ersetzt den frueheren WSL2-Plan (SIMULATOR-KANDIDATEN.md): Build und Lauf
# komplett im Image, der TLM->FMU-Wrapper koppelt von aussen. Multi-Stage:
# das Laufzeit-Image bleibt schlank. Feste Release-Version (E23): der master
# vom Oktober 2026 stuerzt mit dem MLPS-Harness beim ersten SIM ab (E22).
FROM docker.io/library/debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
ARG DRAMSYS_VERSION=v5.6.0
RUN git clone --depth 1 --branch "$DRAMSYS_VERSION" https://github.com/tukl-msd/DRAMSys.git
RUN cmake -S DRAMSys -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j"$(nproc)"
# MLPS-TLM-Harness (R6, voller TLM-Pfad): in den Quellbaum einhaengen und
# INKREMENTELL bauen - die Library-Objekte stammen aus dem Cache-Layer davor,
# es kompiliert nur der Harness (Sekunden bis wenige Minuten).
COPY harness /src/DRAMSys/apps/mlps-harness
RUN echo 'add_subdirectory(apps/mlps-harness)' >> /src/DRAMSys/CMakeLists.txt \
    && cmake -S DRAMSys -B build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build -j"$(nproc)" --target mlps_dramsys_harness
# Alle erzeugten Shared Libraries pfadunabhaengig einsammeln (28.07.: das
# Binary haengt an libdramsys.so; wo CMake die .so ablegt, variiert je Layout).
RUN mkdir -p /out/lib \
    && find /src/build -name 'lib*.so*' -exec cp -a {} /out/lib/ \;

FROM docker.io/library/debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/build/bin /opt/dramsys/bin
COPY --from=build /out/lib /opt/dramsys/lib
COPY --from=build /src/DRAMSys/configs /opt/dramsys/configs
ENV LD_LIBRARY_PATH=/opt/dramsys/lib
WORKDIR /opt/dramsys
# Binaername laut Build-Log: "Linking CXX executable ../../bin/DRAMSys"
# (Target dramsys_cli) - Linux ist case-sensitiv, also exakt so.
ENTRYPOINT ["/opt/dramsys/bin/DRAMSys"]
# Smoke: R6-Schritt 20 listet /opt/dramsys/configs und nimmt die erste JSON.
