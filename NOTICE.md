# Notices

SimCrate's own code is licensed under the Eclipse Public License 2.0 ([LICENSE.md](LICENSE.md)).
This file lists the third-party components that SimCrate contains, redistributes, or fetches
while building its images. Each keeps its own license; the license texts ship with the
respective sources, packages, or jar files.

## Contained in this repository

| Path | Origin | License |
|---|---|---|
| `sims/gem5/base/harness/tlm-stats.cc`, `tlm-stats.hh` | gem5 (`util/tlm`), Copyright (c) 2014 ARM Limited | BSD 3-Clause, notice in the file header |
| `slingshot/patches/standalone.patch` | changes to Palladio-Analyzer-Slingshot | Eclipse Public License 2.0 (as the patched project) |

## Redistributed as a release asset

`slingshot-lib-<id>.zip` (release `slingshot-lib-<id>` of this repository) is an unchanged mirror
of the Eclipse and Palladio bundles listed in [`slingshot/lock.json`](slingshot/lock.json),
which name their source update sites. The bundles are mostly under the Eclipse Public License
2.0; each jar carries its own license and notice files (`about.html`, `META-INF`).

## Fetched while building the images

| Component | Version | Source | License |
|---|---|---|---|
| Renode (base image `antmicro/renode`) | 1.16.1 | Docker Hub | MIT |
| DRAMSys | v5.6.0 | github.com/tukl-msd/DRAMSys | BSD 3-Clause |
| gem5 (optional) | v25.1.0.1 | github.com/gem5/gem5 | BSD-style, see its `LICENSE` and file headers |
| SystemC (for gem5) | 2.3.4 | github.com/accellera-official/systemc | Apache 2.0 |
| Palladio-Analyzer-Slingshot | upstream commit in `slingshot/fork.env` | github.com/PalladioSimulator | Eclipse Public License 2.0 |
| Palladio example model `Minimum_Project_Example` (five files) | commit in `models/upstream.env` | github.com/PalladioSimulator/Palladio-Example-Models | see that repository; fetched by `tools/fetch_models.py`, not redistributed |
| Eclipse and Palladio bundles | as in `slingshot/lock.json` | download.eclipse.org, updatesite.palladio-simulator.com | mostly Eclipse Public License 2.0 |
| Eclipse Temurin JDK/JRE | 17, 21 | Docker Hub | GPL 2.0 with Classpath Exception |
| Python | 3.12 (`python:3.12-slim`) | Docker Hub | PSF License |
| grpcio, grpcio-tools | 1.84.0 | PyPI | Apache 2.0 |
| protobuf | 6.31 or later, as resolved by pip | PyPI | BSD 3-Clause |
| PyYAML | 6 or later, as resolved by pip | PyPI | MIT |
| typing_extensions | as resolved by pip | PyPI | PSF License |
| Debian, Ubuntu base images and packages | bookworm, 22.04 | Docker Hub, distribution mirrors | various, see the distributions |

SimCrate does not publish container images; every image is built locally from these sources.
