#!/usr/bin/env bash
# One-time setup: create a persistent, narrowly-scoped IAM role that
# schism-corie clusters run as (via ~/.sky/config.yaml's aws.remote_identity,
# pattern-matched to the "schism-corie" cluster name only -- SkyPilot's
# per-task `config:` field doesn't accept an `aws:` key), so runs can upload
# their own output to S3 with no credentials of any kind touching the VM.
#
# Idempotent -- safe to re-run; does nothing if the role/config already exist.
#
# Usage:
#   AWS_PROFILE=<profile> ./setup-runner-role.sh <bucket-name>
set -euo pipefail

BUCKET="${1:?Usage: $0 <bucket-name>}"
ROLE_NAME="schism-corie-runner"

python3 - "$ROLE_NAME" <<'PYEOF'
import sys
import pathlib
role_name = sys.argv[1]
path = pathlib.Path.home() / ".sky" / "config.yaml"
path.parent.mkdir(parents=True, exist_ok=True)

try:
    import yaml
except ImportError:
    print("PyYAML not available -- skipping ~/.sky/config.yaml update; "
          f"add aws.remote_identity.schism-corie: {role_name} to it yourself.")
    sys.exit(0)

config = {}
if path.exists():
    config = yaml.safe_load(path.read_text()) or {}

aws_cfg = config.setdefault("aws", {})
ri = aws_cfg.get("remote_identity")
# Schema is a LIST of single-key {pattern: role} mappings, first match wins.
if isinstance(ri, list):
    entries = ri
elif isinstance(ri, str):
    entries = [{"*": ri}]
else:
    entries = []

if not any("schism-corie" in e for e in entries if isinstance(e, dict)):
    entries.insert(0, {"schism-corie": role_name})
if not any("*" in e for e in entries if isinstance(e, dict)):
    entries.append({"*": "SERVICE_ACCOUNT"})

aws_cfg["remote_identity"] = entries

path.write_text(yaml.safe_dump(config, default_flow_style=False))
print(f"Updated {path}: aws.remote_identity now routes 'schism-corie' clusters to {role_name}")
PYEOF

if aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
  echo "Role ${ROLE_NAME} already exists -- nothing more to do."
  exit 0
fi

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

cat > "$tmpdir/s3-policy.json" <<EOF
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

echo "Creating IAM role ${ROLE_NAME} (S3 write access to ${BUCKET} only)..."
aws iam create-role --role-name "$ROLE_NAME" \
  --assume-role-policy-document "file://$tmpdir/trust-policy.json" >/dev/null
aws iam put-role-policy --role-name "$ROLE_NAME" \
  --policy-name schism-corie-bucket-write \
  --policy-document "file://$tmpdir/s3-policy.json"
aws iam create-instance-profile --instance-profile-name "$ROLE_NAME" >/dev/null
aws iam add-role-to-instance-profile --instance-profile-name "$ROLE_NAME" --role-name "$ROLE_NAME"

echo "Done. Clusters named 'schism-corie' will now run as ${ROLE_NAME} automatically."
