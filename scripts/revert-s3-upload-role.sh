#!/usr/bin/env bash
# Undo create-s3-upload-role.sh: restore the cluster's original IAM instance
# profile, drop the IMDS hop-limit back to 1, and delete the temporary role.
#
# Usage:
#   AWS_PROFILE=<profile> ./revert-s3-upload-role.sh <association-id> <original-profile-name> <instance-id> [region]
set -euo pipefail

ASSOC_ID="${1:?Usage: $0 <current-association-id> <original-profile-name> <instance-id> [region]}"
ORIGINAL_PROFILE="${2:?Usage: $0 <current-association-id> <original-profile-name> <instance-id> [region]}"
INSTANCE_ID="${3:?Usage: $0 <current-association-id> <original-profile-name> <instance-id> [region]}"
REGION="${4:-us-east-1}"
ROLE_NAME="schism-corie-s3-upload"

echo "Restoring original instance profile (${ORIGINAL_PROFILE})..."
aws ec2 replace-iam-instance-profile-association \
  --association-id "$ASSOC_ID" \
  --iam-instance-profile "Name=${ORIGINAL_PROFILE}" \
  --region "$REGION" >/dev/null

echo "Restoring IMDS hop-limit to 1..."
aws ec2 modify-instance-metadata-options \
  --instance-id "$INSTANCE_ID" --http-put-response-hop-limit 1 --region "$REGION" >/dev/null

echo "Deleting temporary role/policy/instance-profile..."
aws iam delete-role-policy --role-name "$ROLE_NAME" --policy-name schism-corie-bucket-write 2>/dev/null || true
aws iam remove-role-from-instance-profile --instance-profile-name "$ROLE_NAME" --role-name "$ROLE_NAME" 2>/dev/null || true
aws iam delete-instance-profile --instance-profile-name "$ROLE_NAME" 2>/dev/null || true
aws iam delete-role --role-name "$ROLE_NAME" 2>/dev/null || true

echo "Done."
