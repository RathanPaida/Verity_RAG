#!/usr/bin/env bash
# Run an image the way production does - read-only root, no extra privileges, two processes, real Atlas Search, no
# local search fallback - and use it end to end: upload, ask, cited answer, purge. Only the models are offline.
#   scripts/test_container.sh verity:local
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash on Windows would rewrite /tmp
IMAGE=${1:?usage: test_container.sh IMAGE}
DB_IMAGE=${DB_IMAGE:-mongodb/mongodb-atlas-local:8.0}
NAME=verity-container-test
PORT=${PORT:-18080}
KEY=container-test
CONFIG=(-e "MONGODB_URI=mongodb://$NAME-db:27017/?directConnection=true" -e LLM_PROVIDER=fake
  -e EMBEDDING_PROVIDER=hash -e EMBEDDING_DIM=256 -e SHARED_STATE=mongo -e ALLOW_SEARCH_FALLBACK=0)

cleanup() {
  docker rm -f "$NAME" "$NAME-db" > /dev/null 2>&1 || true
  docker network rm "$NAME" > /dev/null 2>&1 || true
}
trap cleanup EXIT
cleanup

echo "== production refuses an unsafe configuration"
if refusal=$(docker run --rm "${CONFIG[@]}" -e ENV=production "$IMAGE" 2>&1); then
  echo "started although the configuration is invalid"; exit 1
fi
grep -q "refusing to start" <<< "$refusal" || { tail -5 <<< "$refusal"; exit 1; }

echo "== database and search indexes"
docker network create "$NAME" > /dev/null
docker run -d --name "$NAME-db" --network "$NAME" --memory 2g "$DB_IMAGE" > /dev/null
for _ in $(seq 1 60); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' "$NAME-db")" = healthy ] && break
  sleep 2
done
docker run --rm --network "$NAME" "${CONFIG[@]}" "$IMAGE" python -m scripts.setup_db | tail -1

echo "== service"
docker run -d --name "$NAME" --network "$NAME" -p "127.0.0.1:$PORT:8080" --read-only --tmpfs /tmp --cap-drop ALL \
  --security-opt no-new-privileges "${CONFIG[@]}" -e VERITY_API_KEY="$KEY" "$IMAGE" > /dev/null
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$PORT/readyz" 2> /dev/null && break
  sleep 1
done
echo
VERITY_KEY=$KEY "${PYTHON:-python3}" "$(dirname "$0")/smoke_test.py" --url "http://127.0.0.1:$PORT" \
  || { docker logs "$NAME" 2>&1 | tail -40; exit 1; }
[ "$(docker exec "$NAME" id -u)" != 0 ] || { echo "the container runs as root"; exit 1; }
echo "container test passed"
