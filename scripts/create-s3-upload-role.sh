#!/usr/bin/env bash
# Attach a narrowly-scoped IAM instance role to a running SkyPilot cluster's
# head node, so it can upload run outputs directly to S3 without any
# long-lived credentials ever touching the VM.
#
# Usage:
#   AWS_PROFILE=<profile> ./create-s3-upload-role.sh <bucket-name> <instance-id> [region]
#
# What this does, and why each step is needed:
#   1. Creates an IAM role (schism-corie-s3-upload) trusted by ec2.amazonaws.com,
#      with an inline policy scoped to s3:PutObject/ListBucket on just <bucket-name>.
#   2. Swaps the instance's IAM instance profile from SkyPilot's own
#      (skypilot-v1) to this dedicated one, via replace-iam-instance-profile-
#      association. The original association ID is printed so it can be
#      restored afterward with revert-s3-upload-role.sh.
#   3. Raises the instance's IMDS hop-limit from 1 to 2. SkyPilot runs jobs
#      inside a Docker container on the VM; the default hop-limit of 1 blocks
#      the extra network hop needed to reach the instance metadata service
#      (and thus the role's credentials) from inside that container.
#
# This is a real, if narrow and temporary, security-posture change (a role
# grant + a metadata-hardening rollback) -- read what it does before running
# it against a cluster you care about, and run revert-s3-upload-role.sh
# afterward.
set -euo pipefail

BUCKET="${1:?Usage: $0 <bucket-name> <instance-id> [region]}"
INSTANCE_ID="${2:?Usage: $0 <bucket-name> <instance-id> [region]}"
REGION="${3:-us-east-1}"
ROLE_NAME="schism-corie-s3-upload"

tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

cat > "$tmpdir/trust-policy.json" <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow", "Principal": { "Service": "ec2.amazonaws.com" }, "Action": "sts:AssumeRole" }
  ]
}
EOF

cat > "$tmpdir/s3-upload-policy.json" <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:ListBucket"],
      "Resource": ["arn:aws:s3:::${BUCKET}", "arn:aws:s3:::${BUCKET}/*"]
    }
  ]
}
EOF

echo "Creating IAM role ${ROLE_NAME}..."
aws iam create-role --role-name "$ROLE_NAME" \
  --assume-role-policy-document "file://$tmpdir/trust-policy.json" >/dev/null

aws iam put-role-policy --role-name "$ROLE_NAME" \
  --policy-name schism-corie-bucket-write \
  --policy-document "file://$tmpdir/s3-upload-policy.json"

aws iam create-instance-profile --instance-profile-name "$ROLE_NAME" >/dev/null
aws iam add-role-to-instance-profile --instance-profile-name "$ROLE_NAME" --role-name "$ROLE_NAME"

echo "Waiting for IAM propagation..."
sleep 10

echo "Recording existing instance profile association (for revert)..."
ORIGINAL_ASSOC_ID=$(aws ec2 describe-iam-instance-profile-associations --region "$REGION" \
  --filters "Name=instance-id,Values=${INSTANCE_ID}" \
  --query "IamInstanceProfileAssociations[0].AssociationId" --output text)
ORIGINAL_PROFILE_NAME=$(aws ec2 describe-iam-instance-profile-associations --region "$REGION" \
  --filters "Name=instance-id,Values=${INSTANCE_ID}" \
  --query "IamInstanceProfileAssociations[0].IamInstanceProfile.Arn" --output text | sed 's|.*/||')
echo "  original association: $ORIGINAL_ASSOC_ID ($ORIGINAL_PROFILE_NAME)"
echo "$ORIGINAL_PROFILE_NAME" > "$tmpdir/../schism-corie-original-profile.txt" 2>/dev/null || true
echo "$ORIGINAL_PROFILE_NAME"

echo "Swapping instance profile to ${ROLE_NAME}..."
NEW_ASSOC_ID=$(aws ec2 replace-iam-instance-profile-association \
  --association-id "$ORIGINAL_ASSOC_ID" \
  --iam-instance-profile "Name=${ROLE_NAME}" \
  --region "$REGION" \
  --query "IamInstanceProfileAssociation.AssociationId" --output text)

echo "Raising IMDS hop-limit to 2 (required to reach IMDS from inside SkyPilot's Docker container)..."
aws ec2 modify-instance-metadata-options \
  --instance-id "$INSTANCE_ID" --http-put-response-hop-limit 2 --region "$REGION" >/dev/null

cat <<EOF

Done. Save these for revert-s3-upload-role.sh:
  ORIGINAL_PROFILE_NAME=$ORIGINAL_PROFILE_NAME
  NEW_ASSOCIATION_ID=$NEW_ASSOC_ID

Wait ~15s for propagation, then verify from the cluster with:
  ssh <cluster-name> "mv -f ~/.aws/credentials ~/.aws/credentials.bak-do-not-use 2>/dev/null; aws sts get-caller-identity"

Note: SkyPilot syncs your full local ~/.aws/credentials (every profile) to
the cluster. Those static credentials are checked BEFORE the instance role
in the default credential chain, so if a [default] profile exists there
with invalid/expired keys, the instance role's credentials are silently
shadowed. Moving that file aside (as above) is what makes the role visible.
EOF
