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

# Retrieve results (see "Retrieving output data" below for the S3 route
# used when output is too large to pull to a laptop), then tear down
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
3. **`columbia.vims.edu`'s TLS cert is expired server-side** (not a local
   CA-trust issue). `svn export` needs
   `--trust-server-cert-failures=unknown-ca,expired,cn-mismatch,other`.
4. **`mpirun` needs `--use-hwthread-cpus`** on 2-threads-per-core cloud
   instances (e.g. `c6i.12xlarge` = 24 physical cores / 48 vCPUs) — OpenMPI's
   default slot count is physical cores, so `-np 40` exceeds it without this
   flag.
5. **SCHISM writes its own log to `outputs/mirror.out`**, not stdout —
   check that file (not the `run:` block's captured stdout) for the
   `Run completed successfully` message.

## Retrieving output data (when it's too big to pull to a laptop)

`OLDIO` output (one raw file per MPI rank per output interval) runs large —
a single 28-day `Test_CORIE` run produced ~59GB, not a size you want to pull
over `rsync` to a modest laptop. `scripts/` has a small, reusable pipeline
for staging it into S3 directly from the cluster instead, using a scoped
IAM instance role rather than any long-lived credentials:

```bash
INSTANCE_ID=$(aws ec2 describe-instances --region us-east-1 \
  --filters "Name=tag:ray-cluster-name,Values=schism-corie*" "Name=instance-state-name,Values=running" \
  --query "Reservations[].Instances[].InstanceId" --output text)

aws s3 mb s3://<your-bucket-name> --region us-east-1

# Attaches a bucket-scoped role, swaps it onto the cluster, and raises the
# VM's IMDS hop-limit 1 -> 2 (see script comments for why). Prints the
# original association ID and profile name -- save both for the revert step.
./scripts/create-s3-upload-role.sh <your-bucket-name> "$INSTANCE_ID"

./scripts/upload-outputs-to-s3.sh schism-corie <your-bucket-name>

# Restore the cluster's original instance profile, drop the hop-limit back
# to 1, and delete the temporary role.
./scripts/revert-s3-upload-role.sh <association-id> <original-profile-name> "$INSTANCE_ID"
```

**Gotcha this works around:** SkyPilot syncs your entire local
`~/.aws/credentials` (every profile you have configured, not just the active
one) to the cluster. Those static keys are checked *before* the instance
role in the default AWS credential chain — if a `[default]` profile with
stale/invalid keys exists there, it silently shadows a perfectly good
instance role and every `aws` call on the cluster fails with
`InvalidClientTokenId`, which looks like a role/permissions problem but
isn't one. `upload-outputs-to-s3.sh` moves that file aside before syncing.

## Validation

A full 28-day run (`rnday=28`, `dt=90`, 26,880 steps) completed successfully
on AWS `c6i.12xlarge` in ~3.7 hours, matching the reference log
(`mirror.out.ref`) step count, with an empty `fatal.error` and physically
sane tidal elevations (final `average |eta|` ≈ 1.57 m). Output (~59GB,
`OLDIO` per-rank NetCDF + hotstart files) is not committed to this repo.
