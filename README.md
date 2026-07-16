# SCHISM on SkyPilot: Test_CORIE example

Runs the SCHISM ocean model's `Test_CORIE` example (Columbia River estuary,
28-day real-tide/atmospheric-forcing hindcast) on a single cloud VM via
[SkyPilot](https://skypilot.co), building SCHISM from source, and uploads
its own output to S3 as part of the run.

## One-time setup

```bash
pip install "skypilot[aws,gcp]"
sky check                                        # confirm at least one cloud is enabled

aws s3 mb s3://<your-bucket-name> --region us-east-1
./scripts/setup-runner-role.sh <your-bucket-name>  # persistent, scoped IAM role -- see below
```

If you use a bucket name other than the default baked into `schism-corie.yaml`
(`envs.BUCKET`), update that value too.

## Quick start

```bash
sky launch --dryrun schism-corie.yaml            # sanity-check + cost estimate

# Smoke test: shortened 1-day run to validate the whole pipeline first
sky launch -y -c schism-corie schism-corie.yaml --env RNDAY_OVERRIDE=1

# Full 28-day run (reuses the cached build/data via sky exec)
sky exec schism-corie schism-corie.yaml --env RNDAY_OVERRIDE=28

# Output is already in S3 by the time the run above finishes (see "What
# this does"). Tear down when done -- though the cluster also auto-tears
# itself down after 30 idle minutes regardless (see below).
sky down schism-corie
```

## What this does

- Provisions a single VM (`cpus: 40+`, sized to match the reference run's
  40 MPI ranks) on whichever of AWS/GCP is enabled and cheapest. Runs
  directly on the VM, not inside a container -- there's no isolation benefit
  to gain from containerizing a single-tenant HPC build, and it only adds a
  network hop that complicates instance-metadata (and thus credential)
  access (see the retired Docker-based approach, git history, for what that
  cost us).
- `~/.sky/config.yaml`'s `aws.remote_identity` (pattern-matched to the
  `schism-corie` cluster name) attaches a dedicated, narrowly-scoped IAM
  role (S3 write to exactly one bucket, nothing else) instead of SkyPilot's
  own shared default role -- see "One-time setup".
- `resources.autostop` tears the cluster down automatically after 30 idle
  minutes (no running job, no SSH session). This exists because a real run
  of this pipeline once sat idle for **~49 hours** after finishing (~$99 in
  unnecessary compute) simply because nobody remembered `sky down`.
- `setup:` installs build deps via apt, clones
  [schism-dev/schism](https://github.com/schism-dev/schism), builds `pschism`
  with CMake, and pulls the `Test_CORIE` test case data via `svn export`.
- `run:` copies the built executable, optionally shortens `rnday` for a
  smoke test, runs `mpirun ... ./pschism`, and then syncs `outputs/` to a
  **per-run** S3 prefix (timestamp + rnday, e.g.
  `outputs/20260716T012233Z-rnday1/`) using the instance's own role -- no
  separate upload step needed, and no risk of one run's sync overwriting
  another's (see the incident note under "The IAM role" below). Skips
  re-running `mpirun` if `outputs/mirror.out` already shows a completed run,
  so re-invoking (e.g. after an interrupted sync) doesn't redo the compute.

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
   flag. Unrelated to the container/VM question above -- this is purely about
   vCPU vs. physical core counts on the instance itself.
5. **SCHISM writes its own log to `outputs/mirror.out`**, not stdout —
   check that file (not the `run:` block's captured stdout) for the
   `Run completed successfully` message.

## The IAM role (`scripts/setup-runner-role.sh` / `teardown-runner-role.sh`)

`setup-runner-role.sh <bucket-name>` is a one-time, idempotent step: it
creates a persistent `schism-corie-runner` IAM role (trust: `ec2.amazonaws.com`;
permissions: `s3:PutObject`/`s3:ListBucket` on exactly the bucket you name,
nothing else) and an instance profile wrapping it, and adds a
`schism-corie: schism-corie-runner` entry to `~/.sky/config.yaml`'s
`aws.remote_identity` list (pattern-matched by cluster name, so it only
affects clusters named `schism-corie` -- everything else keeps SkyPilot's
normal default role). This attaches the role to every launch automatically
-- no per-run credential setup, no swapping SkyPilot's own instance profile
back and forth.

`teardown-runner-role.sh` deletes the role, if you're done with this project
entirely. Day-to-day, you don't need it -- just `sky down`.

**A gotcha worth knowing regardless of the above:** SkyPilot's *default*
`remote_identity` behavior on AWS (when nothing overrides it) uploads your
*entire* local `~/.aws/credentials` file -- every profile configured on your
machine, not just the active one -- to the cluster. Those static keys are
checked *before* any instance role in AWS's default credential chain -- if a
`[default]` profile with stale/invalid keys happens to exist there, it
silently shadows a perfectly good instance role, and every `aws` call on the
cluster fails with `InvalidClientTokenId`, which looks like a role/permissions
problem but isn't one. Naming a role explicitly via `remote_identity` (as
this repo does) avoids that upload entirely -- confirmed empirically:
`ssh schism-corie "ls ~/.aws/"` shows no such directory at all with this
setup, and `aws sts get-caller-identity` on the cluster correctly reports
the assumed `schism-corie-runner` role.

**An incident this design fixes:** an earlier version of this pipeline
synced every run to the same fixed `outputs/` S3 prefix. Running a 1-day
smoke test after a real 28-day run had already been uploaded silently
overwrote that 28-day run's results -- same rank count means identical
filenames, and `aws s3 sync` has no collision protection and nothing was
using bucket versioning. The real 28-day output was unrecoverable. `run:`
now writes to a unique, timestamped prefix per invocation specifically to
make that impossible going forward.

## Validation

A full 28-day run (`rnday=28`, `dt=90`, 26,880 steps) completed successfully
on AWS `c6i.12xlarge` in ~3.7 hours, matching the reference log
(`mirror.out.ref`) step count, with an empty `fatal.error` and physically
sane tidal elevations (final `average |eta|` ≈ 1.57 m). Total compute cost
for that validated pipeline (smoke test + full run) was under $15 -- a
separate, unrelated ~49-hour idle stretch afterward (now prevented by
`resources.autostop`) cost roughly $99 more and is not part of that figure.
Output (~59GB, `OLDIO` per-rank NetCDF + hotstart files) is not committed to
this repo; it lives in S3.
