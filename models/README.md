# Models

`Minimum_Project/` holds the Palladio example model `Minimum_Project_Example` from
[Palladio-Example-Models](https://github.com/PalladioSimulator/Palladio-Example-Models)
with a usage model (`fallstudie.usagemodel`) and monitoring (`mlps.measuringpoint`,
`mlps.monitorrepository`) added. Only these additions are part of SimCrate: the example model itself
is referenced, not redistributed. `tools/fetch_models.py` downloads its five files at the commit
pinned in `upstream.env`; the `detailed` image build and the Slingshot acceptance test call it. The `detailed`
service loads its resource environment and allocation (`MLPS_ALLOCATION` in
`sims/detailed/simhost.yaml`); the Slingshot acceptance test (`slingshot/test/`) runs it.

The files are kept byte-identical, line endings and BOM included (`.gitattributes`: `-text`).
`SOURCE.sha256` pins all eight files; `python3 tools/fetch_models.py` fetches the missing ones and
checks them all.
