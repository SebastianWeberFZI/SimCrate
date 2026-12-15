# SimCrate

SimCrate provides simulators of different levels of detail as container services behind one
interface: **FMI 3.0 co-simulation over gRPC**, one remote call per `fmi3` function. A client
reaches every simulator the same way and builds none of them. A generic **simulator host**
adapts an existing simulator through a small driver, and a **hub** leases simulator sessions
(slots) to concurrent clients.

```
 client (FMI 3.0 client, e.g. simhost/examples/fmi_client.py)
   |  leases (REST)            +-----------------------------------+
   +-------------------------> | hub: slots, leases, admission     |
   |                           +-----------------------------------+
   |  FMI 3.0 over gRPC              | Describe (gRPC), every 5 s
   v                                 v
 +-----------+ +------------+ +-----------+ +------------+ +-----------+ +------------------+
 | coarse    | | detailed   | | renode    | | dramsys    | | gem5      | | renode_dramsys   |
 | queueing  | | Slingshot  | | Renode    | | DRAMSys    | | gem5      | | composite:       |
 | model (C) | | resources  | | 1.16.1    | | 5.6.0      | | v25.1.0.1 | | renode + dramsys |
 +-----------+ +------------+ +-----------+ +------------+ +-----------+ +------------------+
   one container per service: simulator host (Python, gRPC) + driver + simulator at a pinned release
```

| Service | Simulator | Driver | Port | First build |
|---|---|---|---|---|
| `coarse` | analytical queueing model (processor sharing), C library | `fmi3` | 50051 | minutes |
| `detailed` | resource simulation of the Palladio simulator Slingshot | `lineproto` (Java child) | 50052 | minutes (downloads 56 MB of jars) |
| `renode` | Renode 1.16.1 with a Cortex-M guest | `lineproto` (Java child) | 50053 | minutes |
| `dramsys` | DRAMSys 5.6.0 (SystemC TLM) | `lineproto` (Java child) | 50054 | up to 30 min |
| `gem5` | gem5 v25.1.0.1 (ARM, util/tlm) | `lineproto` (Java child) | 50055 | 2-4 h, optional |
| `renode_dramsys` | composite: renode serves the jobs, dramsys observes them | `composite` | 50057 | none (hub image) |

Afterwards the stack starts in seconds; `setup-report.txt` records the measured build times.

## Quick start

**Requirements:** Docker with Compose v2 (Docker Desktop on Windows/macOS, Docker Engine on Linux)
or Podman with `podman compose`; an x86-64 machine (tested with 8 and 16 cores; give Docker Desktop
or the Podman machine 8 GB of memory or more). The images of the default setup take about 5 GB of
disk; gem5 builds from source and needs considerably more. Network access to Docker Hub
(base images), GitHub (simulator sources, the jar mirror), PyPI, the Debian and Ubuntu package
mirrors, and for `detailed` `download.eclipse.org` and `updatesite.palladio-simulator.com`.
Besides `git` (or the ZIP download of this repository) nothing else is needed on the host: the
clients run in a container.

```sh
git clone https://github.com/SebastianWeberFZI/SimCrate.git
cd SimCrate
sh setup.sh --quick        # Linux, macOS: hub + coarse only, a few minutes
sh setup.sh                # hub + coarse, detailed, renode, dramsys, renode_dramsys
sh setup.sh --with-gem5    # additionally gem5 (base image built from source, 2-4 h)
```

```powershell
git clone https://github.com/SebastianWeberFZI/SimCrate.git
cd SimCrate
.\setup.ps1 -Quick         # Windows (PowerShell 5.1 or 7)
.\setup.ps1
.\setup.ps1 -WithGem5
# if scripts are blocked: powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Quick
```

The script builds the base images of the simulators and the service images, starts the services,
probes every service through its simulator API, compares the answers of DRAMSys to fixed
inputs with stored references, and finally runs the example client against `coarse`. It prints
one line per check and writes `setup-report.txt` (and the full log `setup.log`). A successful
quick run ends like this (times and fingerprint differ):

```
OK    Image hub                            41 s
OK    Image sim-coarse                     38 s
OK    Start services                       2 containers
OK    Hub answers                          http://127.0.0.1:8090/api/v1/status
OK    Probe sim-coarse (127.0.0.1:50051)   Describe: MlpsQueueingRs level=coarse api=v1 driver=fmi3
OK    Example client coarse = reference    byte-identical (fingerprint 3f2a9c1e0b7d...)

Result: all OK
```

## Trying it out

```sh
sh setup.sh example                           # coarse, fingerprint compared with the local Python reference
sh setup.sh example detailed                  # any other service: compared with a second run over the service
sh setup.sh example renode --jobs 100         # options of simhost/examples/fmi_client.py
sh setup.sh bench --quick                     # benchmark client: one seed, 20 simulated seconds per service
sh setup.sh bench                             # 5 seeds x {200 s, 2,000 s} per service, results in results/bench-<time>/
sh setup.sh fingerprints                      # example client (seed 1, 300 jobs) against every service
sh setup.sh status                            # hub: slots, leases, waiting clients, resources
sh setup.sh logs sim-renode                   # last lines of a service's log
sh setup.sh down                              # stop (images and the hub's data stay)
```

On Windows replace `sh setup.sh` by `.\setup.ps1`. The hub is also reachable from the host:
`http://127.0.0.1:8090/api/v1/status` (browser or `curl`), and `coarse` directly at
`127.0.0.1:50051` (gRPC).

**What the example client does** (`simhost/examples/fmi_client.py`): it leases a slot from the
hub, instantiates the service through FMI 3.0 (`InstantiateCoSimulation`, ...), and replays
the call sequence of a queueing resource on a seeded workload: it submits jobs, advances with
`DoStep`, and reads a completion at every early return. Halfway, it saves the FMU state
(`GetSerializedFMUState`), returns the slot, leases a new one, and restores the
state there. It prints a SHA-256 fingerprint of all completions, the number of remote calls,
the time it waited for them, and the time the service spent in the simulator; the difference
per call is the overhead of the service boundary. For `coarse`, the fingerprint must equal that of
a local pure-Python reference driver (byte identity across the remote FMI interface and the
state transfer); for any service, that of a second run.

**Benchmark client** (`simhost/examples/client_bench.py`): runs the example client for every
service, one run at a time, for seeds 1..N and two horizons, and writes one JSON per run,
`summary.json` (medians per service: wall time per simulated second, start-up, overhead per round
trip) and `table.md`. Wall times depend on the machine and its load; compare them only within one
session on an otherwise idle machine.

## Expected fingerprints

`sh setup.sh fingerprints` (Windows: `.\setup.ps1 fingerprints`) runs the example client with seed 1
and 300 jobs against every running service, moving the state to a second slot halfway, and writes
`results/fingerprints.txt`. The SHA-256 fingerprints must equal these (byte identity across hosts):

| Service | Fingerprint (SHA-256 of all completions) | Checked on |
|---|---|---|
| `coarse` | `090689a9c1ff752a08640588c4bfbc883fa995d6820fed79e1bb97001a166c60` | Python reference driver; Windows 11, Podman 6.1.4; Debian 13, Podman 5.4.2 |
| `detailed` | `675ff92be32eb54c6c793226761c93afde4645f5073b868e5055c93a3e497b14` | Windows 11, Podman 6.1.4 |
| `dramsys` | `367bf699241bd55bbf0dec9dfdf453c8189efafa696d8581e74138509b2f9814` | Windows 11, Podman 6.1.4; Debian 13, Podman 5.4.2 |
| `renode` | `d5e8f1b206d5eb295771c86d245f94a69f2e2cce4c2a1f5e37be5f15c582bca6` | Windows 11, Podman 6.1.4; Debian 13, Podman 5.4.2 |
| `renode_dramsys` | `d5e8f1b206d5eb295771c86d245f94a69f2e2cce4c2a1f5e37be5f15c582bca6` (equal to `renode`: the observer does not change the primary) | Windows 11, Podman 6.1.4; Debian 13, Podman 5.4.2 |
| `gem5` | `dafc39b2e16c6ee5883d9f88ecf435e9588cb7598623c93eb18eb7ac81a89f79` | Debian 13, Podman 5.4.2 |

## Using a service from your own client

Every service speaks the FMI 3.0 co-simulation API as gRPC (`api/proto/mlps/fmi3/v1/fmi3.proto`):
each `fmi3` function is one RPC, every response carries the `fmi3Status`, and a bidirectional
stream per instance carries the calls without a return value. A second gRPC service on the same
port, the simulator API (`api/proto/mlps/simulator/v1/simulator.proto`), describes the service
(slots, resolved phenomena, observables, CPU time and memory per session). Generate stubs for your
language from these files; `simhost/src/mlps_simhost/drivers/remote.py` is a complete Python client
of the FMI interface. The hub's REST interface is documented at the top of
`simhost/src/mlps_simhost/hub.py`:

```
POST /api/v1/leases {"level": "coarse", "run": "my-client", "wait": 30}   -> endpoint of a slot
PUT  /api/v1/leases/{id}                                                   heartbeat (TTL 60 s)
DELETE /api/v1/leases/{id}                                                 release
GET  /api/v1/status                                                        overview
```

## Adding a simulator

1. Wrap the simulator as an FMI 3.0 library (driver `fmi3`) or as a child process that speaks the
   line protocol of `simhost/src/mlps_simhost/drivers/lineproto.py` (`SET`, `GET`, `STEP`, ...,
   numbers as `%.17g`).
2. Write the host configuration (`sims/<name>/simhost.yaml`): driver, command, slots, port, and
   what the simulator resolves.
3. Write a Containerfile on a base image with the simulator at a pinned release, and pin the
   adapter sources by checksum (`sims/<name>/SOURCE.sha256`, checked by every image build).
4. Add a Compose service to `compose.yml` and an entry to `DEFAULT_REGISTRY` in
   `simhost/src/mlps_simhost/hub.py` (or `PUT /api/v1/simulators/<name>` at run time).

## Tests

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e "simhost[dev]" && sh simhost/gen_proto.sh
pytest simhost/tests                      # drivers, FMI 3.0 API vs. direct calls, hub, admission, composite
sh slingshot/test/determinism.sh          # after sh slingshot/build.sh (Java 21): Slingshot seed determinism
```

The tests need a C compiler for the queueing model; they do not need containers. They include the
byte-identity checks of the paper: the FMI interface over gRPC against direct driver calls, the C
library against the Python reference also after moving the state to a second instance, three clients
waiting for one slot against one client alone, and the composite against its primary.
`sh tools/count-lines.sh` recounts the integration-size columns of the paper's table of services.

## Reproducibility

- Simulators run at pinned releases (Renode 1.16.1, DRAMSys 5.6.0, gem5 v25.1.0.1, Slingshot at a
  pinned commit plus `slingshot/patches/standalone.patch`, its p2 bundles pinned by SHA-256 in
  `slingshot/lock.json`). Third-party simulators are not shipped; the builds fetch them.
- Adapter sources are pinned by SHA-256 (`sims/*/SOURCE.sha256`); every image build checks them.
- Base images carry a label with the checksum of their `sims/<name>/base` folder; `setup.*`
  rebuilds them when the folder changes.
- C builds use `-O2 -ffp-contract=off`. Same seed, same bytes: this is the acceptance criterion of
  every boundary (driver, gRPC, state transfer, concurrent clients), checked by the tests and by
  `setup.*`.
- The Palladio nightly update site keeps only recent builds. `setup.*` therefore downloads a mirror
  of all jars of `slingshot/lock.json` from a release of this repository and checks its SHA-256;
  without it, the build falls back to the update sites.

## Troubleshooting

| Symptom | Remedy |
|---|---|
| `Neither a running Docker ... nor Podman` | start Docker Desktop / the Podman machine; check `docker compose version` |
| a port is taken (8090 or 50051) | set `SIMCRATE_HUB_PORT` / `SIMCRATE_COARSE_PORT` in a `.env` file next to `compose.yml` (the clients run inside the stack and are not affected) |
| `no space left on device` | free disk in Docker Desktop (Troubleshoot > Clean up) or `docker system prune`; the DRAMSys and gem5 builds need several GB of scratch space |
| builds are killed or very slow on Windows | give WSL 2 / the Podman machine more memory (8 GB or more), e.g. in `%UserProfile%\.wslconfig` |
| downloads fail behind a proxy | configure the proxy for the engine (Docker Desktop: Settings > Resources > Proxies) |
| `detailed` fails with `SOURCE PROBLEM` lines | a pinned jar is no longer on the update sites and the mirror download failed; put `slingshot-lib-<id>.zip` from the release into `slingshot/mirror/` |
| Apple silicon or other ARM hosts | not tested; SimCrate has been run on x86-64 only |

## Repository layout

| Path | Contents |
|---|---|
| `setup.sh`, `setup.ps1`, `compose.yml` | build, start, check, try out |
| `api/proto/` | FMI 3.0 API and simulator API (gRPC) |
| `simhost/` | simulator host, drivers (`fmi3`, `lineproto`, `composite`, `reference`), hub, example and benchmark clients, tests |
| `hub/` | Containerfile of the hub (also runs the composite and the clients) |
| `sims/<name>/` | per service: host configuration, Containerfile, adapter sources, base image (`base/`), checksums |
| `slingshot/`, `tools/p2/` | Slingshot without Eclipse: upstream commit + patch, p2 bundles by lock file |
| `tools/fetch_models.py` | fetches and checks the upstream files of the example model |
| `models/` | additions to the Palladio example model used by `detailed`; the model itself is fetched at a pinned commit |

## Origin and naming

SimCrate was extracted from MLPS, a multi-level performance simulator that drives Palladio models
with Slingshot and switches between these services at run time; MLPS is a client of SimCrate and
not part of this repository. Interface names keep their origin: the Python package
`mlps_simhost`, the commands `mlps-simhost` and `mlps-hub`, the protobuf packages `mlps.*`, and the
variables `MLPS_*` inside the containers. Comments refer to design decisions as `E<n>`, `D<n>` or
`X<n>`; that decision record belongs to MLPS. Some adapter and base-image sources carry German
comments from the predecessor; they are pinned by checksum and kept as they are.

The Renode service runs a prebuilt Cortex-M guest program (`sims/renode/runtime/renode-worker-multi.elf`)
that executes a demand-scaled amount of work per job.

## License

SimCrate's own code is licensed under the [Eclipse Public License 2.0](LICENSE.md). The simulators
and other third-party components keep their licenses; see [NOTICE.md](NOTICE.md).

## Citing

See [CITATION.cff](CITATION.cff). A paper describing SimCrate has been submitted to the Software
Architecture Showcase of ICSA 2027.
