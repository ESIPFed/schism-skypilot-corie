#!/usr/bin/env bash
# Upload a completed run's outputs/ directory from a SkyPilot cluster to S3,
# using the cluster's IAM instance role (set up via create-s3-upload-role.sh)
# rather than any local credentials.
#
# Usage:
#   ./upload-outputs-to-s3.sh <cluster-name> <bucket-name> [remote-run-dir]
set -euo pipefail

CLUSTER="${1:?Usage: $0 <cluster-name> <bucket-name> [remote-run-dir]}"
BUCKET="${2:?Usage: $0 <cluster-name> <bucket-name> [remote-run-dir]}"
REMOTE_DIR="${3:-~/Test_CORIE}"

# SkyPilot syncs the full local ~/.aws/credentials to the cluster, which
# shadows the instance role in the default credential provider chain if it
# contains a [default] profile (see create-s3-upload-role.sh). Move it aside
# so `aws` falls through to the instance role.
ssh "$CLUSTER" "mv -f ~/.aws/credentials ~/.aws/credentials.bak-do-not-use 2>/dev/null; true"

echo "Verifying the cluster is using its IAM instance role (not local credentials)..."
ssh "$CLUSTER" "aws sts get-caller-identity"

echo "Syncing ${REMOTE_DIR}/outputs/ -> s3://${BUCKET}/outputs/ ..."
ssh "$CLUSTER" "aws s3 sync ${REMOTE_DIR}/outputs/ s3://${BUCKET}/outputs/ --only-show-errors"

echo "Verifying object count/size in the bucket..."
aws s3 ls "s3://${BUCKET}/outputs/" --recursive --summarize --human-readable | tail -3
