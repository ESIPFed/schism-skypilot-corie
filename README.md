# SCHISM on SkyPilot: Test_CORIE example

Runs the SCHISM ocean model's `Test_CORIE` example (Columbia River estuary,
28-day real-tide/atmospheric-forcing hindcast) on a single cloud VM via
[SkyPilot](https://skypilot.co), building SCHISM from source.

## Quick start

```bash
pip install "skypilot[aws,gcp]"
sky check                                   # confirm at least one cloud is enabled

sky launch --dryrun schism-corie.yaml       # sanity-check + cost estimate

# Smoke test: shortened 1-day run to validate the whole pipeline first
sky launch -y -c schism-corie schism-corie.yaml --env RNDAY_OVERRIDE=1

# Full 28-day run (reuses the cached build/data via sky exec)
sky exec schism-corie schism-corie.yaml --env RNDAY_OVERRIDE=28

# Retrieve results, then tear down
rsync -avz schism-corie:~/Test_CORIE/outputs/ ./outputs/
sky down schism-corie
```

## What this does

- Provisions a single VM (`cpus: 40+`, sized to match the reference run's
  40 MPI ranks) on whichever of AWS/GCP is enabled and cheapest.
- `setup:` installs build deps via apt, clones
  [schism-dev/schism](https://github.com/schism-dev/schism), builds `pschism`
  with CMake, and pulls the `Test_CORIE` test case data via `svn export`.
- `run:` copies the built executable, optionally shortens `rnday` for a
  smoke test, and runs `mpirun ... ./pschism`.

## Non-obvious fixes baked into `schism-corie.yaml`

These were found by actually running the pipeline, not just reading docs:

1. **`-DBLD_STANDALONE=ON -DBUILD_TOOLS=ON` must be passed explicitly.**
   SCHISM's own `src/CMakeLists.txt` calls its `define_opt(name, doc, default)`
   macro with arguments in the wrong order for these two flags
   (`define_opt(BLD_STANDALONE "Standalone build mode" ON)` — doc and default
   are swapped relative to the macro's `(name, default, doc)` signature).
   The result: both options silently cache as `OFF`, the `Driver/` subdirectory
   never gets configured, and `make pschism` fails with
   `No rule to make target 'pschism'`. Overriding both on the command line
   sidesteps the bug.
2. **SCHISM's build tags the executable's filename** with the enabled
   options, e.g. `pschism_OLDIO_BLD_STANDALONE_BUILD_TOOLS_TVD-SB` — the
   CMake *target* is `pschism`, but the *binary* is not. `run:` copies via
   `pschism_*` glob rather than a literal name.
2. **`columbia.vims.edu`'s TLS cert is expired server-side** (not a local
   CA-trust issue). `svn export` needs
   `--trust-server-cert-failures=unknown-ca,expired,cn-mismatch,other`.
3. **`mpirun` needs `--use-hwthread-cpus`** on 2-threads-per-core cloud
   instances (e.g. `c6i.12xlarge` = 24 physical cores / 48 vCPUs) — OpenMPI's
   default slot count is physical cores, so `-np 40` exceeds it without this
   flag.
4. **SCHISM writes its own log to `outputs/mirror.out`**, not stdout —
   check that file (not the `run:` block's captured stdout) for the
   `Run completed successfully` message.

## Validation

A full 28-day run (`rnday=28`, `dt=90`, 26,880 steps) completed successfully
on AWS `c6i.12xlarge` in ~3.7 hours, matching the reference log
(`mirror.out.ref`) step count, with an empty `fatal.error` and physically
sane tidal elevations (final `average |eta|` ≈ 1.57 m). Output (~59GB,
`OLDIO` per-rank NetCDF + hotstart files) is not committed to this repo.
