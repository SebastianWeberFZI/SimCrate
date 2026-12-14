# mlps/renode - Renode im Container (D65).
#
# Version 1.16.1 = exakt die native Windows-Version des Prototyps (D40),
# damit das Determinismus-Gate (nativ vs. Container bit-identisch) greift.
# Nach dem ersten erfolgreichen Pull den Digest pinnen (Zeile ersetzen):
#   podman image inspect --format '{{index .RepoDigests 0}}' docker.io/antmicro/renode:1.16.1
FROM docker.io/antmicro/renode:1.16.1

# socat-Bruecke (D65-Befund 28.07.): bindet Renodes Monitor der Container-IP
# nicht auf 0.0.0.0, erreicht das Port-Publish ihn nicht. Die Bruecke lauscht
# garantiert wildcard und reicht nach innen durch (mlps-renode-bridge.sh);
# probe-monitor.ps1 testet beide Betriebsarten und legt die wirksame fest.
#
# Das antmicro-Basis-Image laeuft als Nicht-root (apt scheiterte 28.07. mit
# "Permission denied") -> fuer die Installation UND die Laufzeit auf root:
# im isolierten Container unbedenklich, und /mlps-Mounts lesen sich sorgenfrei.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends socat \
    && rm -rf /var/lib/apt/lists/*
COPY mlps-renode-bridge.sh /usr/local/bin/mlps-renode-bridge.sh
RUN chmod +x /usr/local/bin/mlps-renode-bridge.sh \
    && sed -i 's/\r$//' /usr/local/bin/mlps-renode-bridge.sh

# Laufzeitdateien (mlps-renode.repl, renode-worker-multi.elf) kommen NICHT ins
# Image, sondern werden read-only nach /mlps gemountet (renode-container.cmd) -
# Gast-/Plattform-Aenderungen erfordern so keinen Image-Rebuild.
WORKDIR /mlps

# Monitor-Socket: der Launcher reicht "--plain -P <port>" durch; Renode bindet
# wildcard, docker publisht auf 127.0.0.1:<port>.
ENTRYPOINT ["renode"]
