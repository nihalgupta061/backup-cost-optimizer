#!/usr/bin/env bash
# Run one scheduled job now and exit non-zero if the function reports an error.
# This runs the real job with the deployed configuration.
set -euo pipefail

usage() {
  echo "usage: $0 <snapshots|s3-backup|idle-scan> [project-name]" >&2
  exit 64
}

job="${1:-}"
project="${2:-backup-cost-optimizer}"
case "$job" in
  snapshots | s3-backup | idle-scan) ;;
  *) usage ;;
esac

response="$(mktemp)"
trap 'rm -f "$response"' EXIT

# One attempt and a long read timeout, so a slow job is not started twice.
function_error="$(
  AWS_MAX_ATTEMPTS=1 aws lambda invoke \
    --function-name "${project}-${job}" \
    --cli-read-timeout 910 \
    --query FunctionError \
    --output text \
    "$response"
)"

cat "$response"
echo

if [[ "$function_error" != "None" ]]; then
  echo "job ${job} failed: ${function_error}" >&2
  exit 1
fi
