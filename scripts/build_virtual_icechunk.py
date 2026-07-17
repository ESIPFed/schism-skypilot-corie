#!/usr/bin/env python3
"""Build a virtual Icechunk repo over one schism-corie run's S3 output.

Groups the run's per-variable NetCDF4 files (out2d_*.nc, temperature_*.nc,
salinity_*.nc, etc. -- produced by scribed I/O, OLDIO=OFF) by variable name,
concatenates each group along time with VirtualiZarr (byte-range references,
no data copied), merges all variables into one dataset, and commits it to
an Icechunk repository stored alongside the run's output in S3.

Requires the run to have been built with OLDIO=OFF (see schism-corie.yaml)
-- OLDIO=ON's per-rank schout_*.nc files have no combined global grid and
won't group into anything meaningful.

Usage:
    AWS_PROFILE=<profile> python3 scripts/build_virtual_icechunk.py \\
        --bucket schism-corie-output-097532040392 \\
        --tag 20260717T120000Z-rnday3
"""
import argparse
import os
import re
import sys

import boto3
import icechunk
import xarray as xr
from obspec_utils.registry import ObjectStoreRegistry
from obstore.store import S3Store
from virtualizarr import open_virtual_dataset
from virtualizarr.parsers import HDFParser

# Per-rank restart dumps -- not global analysis output, skip.
EXCLUDE_PREFIXES = ("hotstart_",)
VAR_FILE_RE = re.compile(r"^(?P<var>[A-Za-z0-9]+)_(?P<stack>\d+)\.nc$")


def resolve_aws_credentials() -> tuple[str, str, str | None]:
    """Resolve real (access_key, secret_key, session_token) via boto3.

    obstore/icechunk's own env-var and IMDS-based credential resolution
    doesn't understand AWS_PROFILE (shared-credentials-file profiles) and,
    run from a non-EC2 machine, has no instance-metadata endpoint to fall
    back to -- so boto3 (which does resolve profiles/SSO) is used instead,
    and the result is passed to obstore/icechunk explicitly.
    """
    session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE"))
    creds = session.get_credentials()
    if creds is None:
        raise SystemExit("No AWS credentials found -- check AWS_PROFILE / aws sso login")
    frozen = creds.get_frozen_credentials()
    return frozen.access_key, frozen.secret_key, frozen.token


def cred_kwargs(creds: tuple[str, str, str | None]) -> dict[str, str]:
    """access_key_id/secret_access_key/session_token, omitting session_token if unset.

    obstore/icechunk reject session_token=None outright (they want the key
    absent, not null) -- long-term IAM users (no STS session) hit this.
    """
    access_key, secret_key, token = creds
    kwargs = {"access_key_id": access_key, "secret_access_key": secret_key}
    if token is not None:
        kwargs["session_token"] = token
    return kwargs


def list_variable_groups(bucket: str, prefix: str, region: str) -> dict[str, list[str]]:
    s3 = boto3.client("s3", region_name=region)
    paginator = s3.get_paginator("list_objects_v2")
    groups: dict[str, list[tuple[int, str]]] = {}
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            name = key.rsplit("/", 1)[-1]
            if name.startswith(EXCLUDE_PREFIXES):
                continue
            m = VAR_FILE_RE.match(name)
            if not m:
                continue
            var, stack = m.group("var"), int(m.group("stack"))
            groups.setdefault(var, []).append((stack, f"s3://{bucket}/{key}"))
    if not groups:
        raise SystemExit(f"No variable NetCDF files found under s3://{bucket}/{prefix}")
    return {var: [url for _, url in sorted(files)] for var, files in groups.items()}


def build_virtual_dataset(groups: dict[str, list[str]], registry: ObjectStoreRegistry) -> xr.Dataset:
    parser = HDFParser()
    per_var_datasets = []
    for var, urls in groups.items():
        print(f"  {var}: {len(urls)} stack file(s)")
        opened = [
            open_virtual_dataset(url, registry=registry, parser=parser, loadable_variables=["time"])
            for url in urls
        ]
        combined = (
            # data_vars="minimal": static grid/topology variables (SCHISM_hgrid,
            # face/edge connectivity, etc.) are identical across every stack file
            # and have no native time dimension -- the default data_vars="all"
            # would stack them along time anyway, giving connectivity arrays a
            # spurious extra dimension that xugrid then rejects.
            xr.concat(opened, dim="time", data_vars="minimal", coords="minimal",
                       compat="override", combine_attrs="override")
            if len(opened) > 1
            else opened[0]
        )
        per_var_datasets.append(combined)
    return xr.merge(per_var_datasets, compat="override", combine_attrs="override")


def _repo_storage_and_config(bucket: str, icechunk_prefix: str, region: str, creds: tuple[str, str, str | None]):
    bucket_url = f"s3://{bucket}/"
    storage = icechunk.s3_storage(bucket=bucket, prefix=icechunk_prefix, region=region, **cred_kwargs(creds))
    config = icechunk.RepositoryConfig.default()
    config.set_virtual_chunk_container(
        icechunk.VirtualChunkContainer(bucket_url, icechunk.s3_store(region=region))
    )
    virtual_creds = icechunk.s3_credentials(**cred_kwargs(creds))
    authorize = icechunk.containers_credentials({bucket_url: virtual_creds})
    return storage, config, authorize


def write_to_icechunk(
    ds: xr.Dataset, bucket: str, icechunk_prefix: str, region: str, message: str,
    creds: tuple[str, str, str | None],
) -> None:
    storage, config, authorize = _repo_storage_and_config(bucket, icechunk_prefix, region, creds)
    repo = icechunk.Repository.create(storage, config, authorize_virtual_chunk_access=authorize)
    session = repo.writable_session("main")
    try:
        ds.vz.to_icechunk(session.store)
    except AttributeError:
        ds.virtualize.to_icechunk(session.store)
    session.commit(message)
    print(f"Committed to s3://{bucket}/{icechunk_prefix}")


def verify(bucket: str, icechunk_prefix: str, region: str, creds: tuple[str, str, str | None]) -> None:
    storage, config, authorize = _repo_storage_and_config(bucket, icechunk_prefix, region, creds)
    repo = icechunk.Repository.open(storage, config, authorize_virtual_chunk_access=authorize)
    session = repo.readonly_session("main")
    ds = xr.open_zarr(session.store, consolidated=False, chunks={})
    print("\n--- Verification: opened Icechunk store back with xarray ---")
    print(ds)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bucket", default="schism-corie-output-097532040392")
    p.add_argument("--tag", required=True, help="Run's S3 prefix under outputs/, e.g. 20260717T120000Z-rnday3")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--icechunk-prefix", default=None, help="Defaults to icechunk/<tag>")
    args = p.parse_args()

    icechunk_prefix = args.icechunk_prefix or f"icechunk/{args.tag}"
    outputs_prefix = f"outputs/{args.tag}/"

    creds = resolve_aws_credentials()

    print(f"Scanning s3://{args.bucket}/{outputs_prefix} ...")
    groups = list_variable_groups(args.bucket, outputs_prefix, args.region)
    print(f"Found {len(groups)} variable group(s): {sorted(groups)}")

    registry = ObjectStoreRegistry({
        f"s3://{args.bucket}": S3Store(bucket=args.bucket, region=args.region, **cred_kwargs(creds))
    })

    print("\nVirtualizing (no data copied, byte-range references only)...")
    ds = build_virtual_dataset(groups, registry)
    print(f"\nMerged virtual dataset:\n{ds}")

    write_to_icechunk(
        ds, args.bucket, icechunk_prefix, args.region,
        message=f"Virtual dataset from schism-corie run {args.tag}",
        creds=creds,
    )
    verify(args.bucket, icechunk_prefix, args.region, creds)


if __name__ == "__main__":
    sys.exit(main())
