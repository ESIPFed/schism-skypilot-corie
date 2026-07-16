#!/usr/bin/env bash
# Fully decommission the persistent runner role created by
# setup-runner-role.sh. Only needed if you're done with this project
# entirely -- day-to-day teardown is just `sky down`.
#
# Usage:
#   AWS_PROFILE=<profile> ./teardown-runner-role.sh
set -euo pipefail

ROLE_NAME="schism-corie-runner"

aws iam delete-role-policy --role-name "$ROLE_NAME" --policy-name schism-corie-bucket-write 2>/dev/null || true
aws iam remove-role-from-instance-profile --instance-profile-name "$ROLE_NAME" --role-name "$ROLE_NAME" 2>/dev/null || true
aws iam delete-instance-profile --instance-profile-name "$ROLE_NAME" 2>/dev/null || true
aws iam delete-role --role-name "$ROLE_NAME" 2>/dev/null || true

echo "Done."
