#!/usr/bin/env bash
# Smoke-test a built production image against postgres and redis on localhost.
# Usage: smoke-image.sh <image>
# CONTAINER_ENV holds the container's environment as a JSON object. REDIS_URL is
# separate because the readiness check needs it and the shared CI env does not set it.
set -euo pipefail

image="$1"
env_file="$(mktemp)"
jq -r 'to_entries[] | "\(.key)=\(.value)"' <<<"$CONTAINER_ENV" >"$env_file"
echo "REDIS_URL=${REDIS_URL}" >>"$env_file"

run() {
	docker run --rm --network host --env-file "$env_file" "$image" "$@"
}

# main/settings.py points WEBPACK_LOADER at these; only the image's node stage builds them.
run test -s webpack-stats/default.json
run test -s webpack-stats/staff-dashboard.json
run python manage.py check --deploy
run python manage.py migrate --noinput
# Against the installed packages in the image, not the runner's.
run python manage.py makemigrations --check --dry-run

trap 'docker rm -f image-smoke >/dev/null 2>&1 || true' EXIT
docker run -d --name image-smoke --network host --env-file "$env_file" "$image"
for _ in $(seq 60); do
	if curl -fs -o /dev/null http://localhost:8013/health/readiness/; then
		echo "/health/readiness/ answered 200"
		exit 0
	fi
	if [ "$(docker inspect -f '{{.State.Running}}' image-smoke)" != "true" ]; then
		break
	fi
	sleep 2
done
docker logs image-smoke
curl -sS "http://localhost:8013/health/readiness/?format=json" || true
echo
echo "::error::the image exited or did not answer /health/readiness/ with 200 within 120s"
exit 1
