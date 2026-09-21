#!/usr/bin/env python3
"""Publish a public, gridlook-friendly copy of one schism-corie run.

Copies the run's per-variable NetCDF4 files (server-side, S3 -> S3) into a public
bucket, then builds a virtual Icechunk repo over that copy -- like
build_virtual_icechunk.py -- with four additions so browser viewers such as
gridlook can render it:

1. Geographic node/edge/face coordinates (`*_lon`/`*_lat`). Test_CORIE runs with
   `ics = 1`, so SCHISM writes projected State Plane meters; gridlook expects
   degrees. The mesh variable's `node_coordinates` etc. are repointed at the
   lon/lat variables (the projected x/y stay in the store as plain coordinates).
2. A (nface, 3) triangle connectivity array. SCHISM's `SCHISM_hgrid_face_nodes` is
   (nface, 4) padded with a fill value; gridlook only accepts (nface, 3). This
   script refuses to run if the grid actually contains quads.
3. The `SCHISM_hgrid` mesh variable replaced by an int32 scalar (see comment in
   add_geographic_mesh -- zarrita chokes on SCHISM's string-typed one).
4. Virtual chunk container flagged `anonymous`, so readers need no credentials.

Usage:
    AWS_PROFILE=<profile> python3 scripts/publish_public_icechunk.py \\
        --tag 20260717T143705Z-rnday3

The target bucket must already allow public reads (and, for browser access, CORS).
"""
import argparse
import sys

import boto3
import icechunk
import numpy as np
import pyproj
import xarray as xr
from obspec_utils.registry import ObjectStoreRegistry
from obstore.store import S3Store
from virtualizarr import open_virtual_dataset
from virtualizarr.parsers import HDFParser

from build_virtual_icechunk import (
    build_virtual_dataset,
    cred_kwargs,
    list_variable_groups,
    resolve_aws_credentials,
)

NODE_DIM, EDGE_DIM, FACE_DIM = "nSCHISM_hgrid_node", "nSCHISM_hgrid_edge", "nSCHISM_hgrid_face"
MESH_VAR = "SCHISM_hgrid"
GRID_VARS = [f"SCHISM_hgrid_{loc}_{axis}" for loc in ("node", "edge", "face") for axis in "xy"]
FACE_NODES = "SCHISM_hgrid_face_nodes"
TRI_VAR, TRI_DIM = "SCHISM_hgrid_face_triangles", "three"


def oregon_north_meters() -> pyproj.CRS:
    """Test_CORIE's hgrid header: "OR State Plane Coord North NAD27 (m)".

    EPSG:32026 is the same projection in US survey feet; +x_0/+y_0 are always
    meters in PROJ, so only the units need swapping. See the notebook for details.
    """
    base = pyproj.CRS.from_epsg(32026)
    return pyproj.CRS.from_proj4(base.to_proj4().replace("+units=us-ft", "+units=m"))


def copy_netcdfs(
    groups: dict[str, list[str]], dst_bucket: str, dst_prefix: str, dst_region: str
) -> dict[str, list[str]]:
    """Server-side copy each NetCDF to dst (skipping same-size existing objects).

    Returns groups rewritten to the new URLs.
    """
    s3 = boto3.client("s3", region_name=dst_region)
    new_groups: dict[str, list[str]] = {}
    for var, urls in groups.items():
        for url in urls:
            src_bucket, src_key = url.removeprefix("s3://").split("/", 1)
            dst_key = f"{dst_prefix}{src_key.rsplit('/', 1)[-1]}"
            src_size = boto3.client("s3").head_object(Bucket=src_bucket, Key=src_key)["ContentLength"]
            try:
                already = s3.head_object(Bucket=dst_bucket, Key=dst_key)["ContentLength"] == src_size
            except s3.exceptions.ClientError:
                already = False
            if already:
                print(f"  skip {dst_key} (already copied)")
            else:
                print(f"  copy {src_key} -> s3://{dst_bucket}/{dst_key}")
                s3.copy({"Bucket": src_bucket, "Key": src_key}, dst_bucket, dst_key)
            new_groups.setdefault(var, []).append(f"s3://{dst_bucket}/{dst_key}")
    return new_groups


def load_grid(url: str, registry: ObjectStoreRegistry) -> xr.Dataset:
    """Load the (small) grid coordinate/connectivity arrays into memory."""
    return open_virtual_dataset(
        url, registry=registry, parser=HDFParser(), loadable_variables=[*GRID_VARS, FACE_NODES]
    )


def add_geographic_mesh(ds: xr.Dataset, grid: xr.Dataset, crs: pyproj.CRS) -> xr.Dataset:
    to_lonlat = pyproj.Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    mesh = dict(ds[MESH_VAR].attrs)
    new_vars = {}
    for loc, dim in (("node", NODE_DIM), ("edge", EDGE_DIM), ("face", FACE_DIM)):
        lon, lat = to_lonlat.transform(grid[f"SCHISM_hgrid_{loc}_x"].values, grid[f"SCHISM_hgrid_{loc}_y"].values)
        common = {"location": loc, "mesh": MESH_VAR}
        new_vars[f"SCHISM_hgrid_{loc}_lon"] = xr.Variable(
            dim, lon, {"standard_name": "longitude", "long_name": f"Longitude of {loc}s",
                       "units": "degrees_east", "axis": "X", **common})
        new_vars[f"SCHISM_hgrid_{loc}_lat"] = xr.Variable(
            dim, lat, {"standard_name": "latitude", "long_name": f"Latitude of {loc}s",
                       "units": "degrees_north", "axis": "Y", **common})
        mesh[f"{loc}_coordinates"] = f"SCHISM_hgrid_{loc}_lon SCHISM_hgrid_{loc}_lat"

    faces = grid[FACE_NODES].values
    faces = np.where(np.isnan(faces), -1, faces).astype(np.int64) if faces.dtype.kind == "f" else faces
    if faces.shape[1] > 3 and (faces[:, 3:] > 0).any():
        raise SystemExit("Grid contains quads; gridlook only takes triangles -- triangulate them first.")
    new_vars[TRI_VAR] = xr.Variable(
        (FACE_DIM, TRI_DIM), faces[:, :3].astype(np.int32),
        {"cf_role": "face_node_connectivity", "start_index": 1, "units": "1",
         "long_name": "Triangle-node connectivity table (first 3 columns of SCHISM_hgrid_face_nodes)"})
    mesh["face_node_connectivity"] = TRI_VAR

    out = ds.assign_coords(**{k: v for k, v in new_vars.items() if k.endswith(("_lon", "_lat"))})
    out = out.assign({TRI_VAR: new_vars[TRI_VAR]})
    # SCHISM writes the mesh variable as a 1-char string array; zarr v3 records that as
    # an object-valued data_type (`null_terminated_bytes`) which zarrita can't parse,
    # so gridlook silently fails mesh detection. UGRID wants a dummy integer scalar.
    out[MESH_VAR] = xr.Variable((), np.int32(0), mesh)
    return out


def public_repo_config(bucket: str, region: str):
    bucket_url = f"s3://{bucket}/"
    config = icechunk.RepositoryConfig.default()
    config.set_virtual_chunk_container(
        icechunk.VirtualChunkContainer(bucket_url, icechunk.s3_store(region=region, anonymous=True))
    )
    authorize = icechunk.containers_credentials({bucket_url: icechunk.s3_credentials(anonymous=True)})
    return config, authorize


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--tag", required=True, help="Run's S3 prefix under outputs/, e.g. 20260717T143705Z-rnday3")
    p.add_argument("--src-bucket", default="schism-corie-output-097532040392")
    p.add_argument("--dst-bucket", default="esip-qhub-public")
    p.add_argument("--dst-prefix", default="rsignell/schism-corie", help="Data goes to <prefix>/<tag>/, repo to <prefix>/<tag>.icechunk")
    p.add_argument("--dst-region", default="us-west-2", help="Region of --dst-bucket (esip-qhub-public is us-west-2)")
    p.add_argument("--src-region", default="us-east-1")
    args = p.parse_args()

    creds = resolve_aws_credentials()
    data_prefix = f"{args.dst_prefix}/{args.tag}/"
    repo_prefix = f"{args.dst_prefix}/{args.tag}.icechunk"

    groups = list_variable_groups(args.src_bucket, f"outputs/{args.tag}/", args.src_region)
    print(f"Copying {sum(map(len, groups.values()))} NetCDF files to s3://{args.dst_bucket}/{data_prefix}")
    groups = copy_netcdfs(groups, args.dst_bucket, data_prefix, args.dst_region)

    registry = ObjectStoreRegistry({
        f"s3://{args.dst_bucket}": S3Store(bucket=args.dst_bucket, region=args.dst_region, **cred_kwargs(creds))
    })
    print("\nVirtualizing the public copy...")
    ds = build_virtual_dataset(groups, registry)
    ds = add_geographic_mesh(ds, load_grid(groups["out2d"][0], registry), oregon_north_meters())

    config, authorize = public_repo_config(args.dst_bucket, args.dst_region)
    storage = icechunk.s3_storage(bucket=args.dst_bucket, prefix=repo_prefix, region=args.dst_region, **cred_kwargs(creds))
    repo = icechunk.Repository.create(storage, config, authorize_virtual_chunk_access=authorize)
    session = repo.writable_session("main")
    ds.vz.to_icechunk(session.store)
    session.commit(f"Public virtual dataset with lon/lat from schism-corie run {args.tag}")
    print(f"Committed to s3://{args.dst_bucket}/{repo_prefix}")

    # Verify exactly as an anonymous reader would see it.
    anon = icechunk.s3_storage(bucket=args.dst_bucket, prefix=repo_prefix, region=args.dst_region, anonymous=True)
    reader = icechunk.Repository.open(anon, config, authorize_virtual_chunk_access=authorize)
    check = xr.open_zarr(reader.readonly_session("main").store, consolidated=False, chunks={})
    print("\n--- Anonymous read-back ---")
    print(check)
    print("elevation[-1] mean:", float(check["elevation"].isel(time=-1).mean()))
    print(f"\nURL: https://{args.dst_bucket}.s3.amazonaws.com/{repo_prefix}")


if __name__ == "__main__":
    sys.exit(main())
