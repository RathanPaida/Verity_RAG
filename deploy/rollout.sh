#!/usr/bin/env bash
# Shift traffic to the revisions tagged "candidate" in steps and go back to the previous ones if they fail.
#
#   PROJECT=p REGION=r deploy/rollout.sh 10 50 100      canary: 10%, then 50%, then everything
#   PROJECT=p REGION=r deploy/rollout.sh 100            all at once
#
# After each step it waits SOAK_S seconds and counts the candidate's responses in Cloud Logging. More than
# MAX_ERROR_PERCENT server errors, or any crash, rolls both services back.
set -euo pipefail
PROJECT=${PROJECT:?set PROJECT}
REGION=${REGION:?set REGION}
SOAK_S=${SOAK_S:-300}
MAX_ERROR_PERCENT=${MAX_ERROR_PERCENT:-2}
SERVICES=(verity-worker verity-api)
STEPS=("$@")
[ ${#STEPS[@]} -gt 0 ] || { echo "usage: rollout.sh PERCENT..." >&2; exit 2; }

run() { gcloud run services "$@" --region "$REGION" --project "$PROJECT"; }

# The revision that serves most of the traffic now, and the one tagged "candidate"
serving() { run describe "$1" --format json | jq -r '[.status.traffic[] | select((.percent // 0) > 0)] | max_by(.percent).revisionName'; }
candidate() { run describe "$1" --format json | jq -r '.status.traffic[] | select(.tag == "candidate").revisionName'; }

declare -A OLD NEW
for s in "${SERVICES[@]}"; do
  OLD[$s]=$(serving "$s")
  NEW[$s]=$(candidate "$s")
  [ -n "${NEW[$s]}" ] && [ "${NEW[$s]}" != null ] || { echo "no candidate revision of $s" >&2; exit 2; }
  echo "$s: ${OLD[$s]} -> ${NEW[$s]}"
done

rollback() {
  echo "::error::rolling back: $1"
  for s in "${SERVICES[@]}"; do
    run update-traffic "$s" --to-revisions "${OLD[$s]}=100" --quiet
  done
  exit 1
}

count() { # revision, extra log filter
  gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.revision_name=\"$1\" AND $2" \
    --project "$PROJECT" --freshness "$((SOAK_S + 30))s" --limit 5000 --format 'value(insertId)' | sed '/^\s*$/d' | wc -l
}

healthy() { # service
  local rev=${NEW[$1]} total errors crashes
  # 503 from the worker asks Pub/Sub for a redelivery; it is part of normal operation, not an error
  local is_error='httpRequest.status>=500'
  [ "$1" = verity-worker ] && is_error='httpRequest.status=500'
  total=$(count "$rev" 'httpRequest.status>0')
  errors=$(count "$rev" "$is_error")
  crashes=$(count "$rev" '(textPayload:"Container called exit" OR textPayload:"Memory limit")')
  echo "$1 $rev: $total requests, $errors server errors, $crashes crashes"
  [ "$crashes" -eq 0 ] && [ $((errors * 100)) -le $((total * MAX_ERROR_PERCENT)) ]
}

for percent in "${STEPS[@]}"; do
  echo "== $percent% to the candidate"
  for s in "${SERVICES[@]}"; do
    if [ "$percent" -eq 100 ] || [ "${OLD[$s]}" = "${NEW[$s]}" ]; then
      run update-traffic "$s" --to-revisions "${NEW[$s]}=100" --quiet
    else
      run update-traffic "$s" --to-revisions "${NEW[$s]}=$percent,${OLD[$s]}=$((100 - percent))" --quiet
    fi || rollback "could not shift traffic of $s"
  done
  [ ${#STEPS[@]} -eq 1 ] && break # no canary: the end-to-end check follows
  sleep "$SOAK_S"
  for s in "${SERVICES[@]}"; do
    healthy "$s" || rollback "$s is unhealthy at $percent%"
  done
done
echo "done: ${NEW[verity-api]} and ${NEW[verity-worker]} serve all traffic"
echo "undo: gcloud run services update-traffic verity-api --to-revisions ${OLD[verity-api]}=100 --region $REGION"
