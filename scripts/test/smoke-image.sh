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
	docker run --rm --network host --env-file "$env_file" "$@"
}

# main/settings.py points WEBPACK_LOADER at these; only the image's node stage builds them.
run "$image" test -s webpack-stats/default.json
run "$image" test -s webpack-stats/staff-dashboard.json
run "$image" python manage.py check --deploy
# What the deploy's pre-deploy step runs (ol-infrastructure
# src/ol_infrastructure/applications/mitxonline/definition.py).
run "$image" python manage.py migrate --noinput
run "$image" python manage.py createcachetable
# Against the installed packages in the image, not the runner's.
run "$image" python manage.py makemigrations --check --dry-run
# Production's collectstatic init container writes to an emptyDir at STATIC_ROOT.
run --mount type=tmpfs,destination=/src/staticfiles,tmpfs-mode=1777 \
	"$image" python manage.py collectstatic --noinput

trap 'docker rm -f image-smoke >/dev/null 2>&1 || true' EXIT
docker run -d --name image-smoke --network host --env-file "$env_file" "$image"
deadline=$((SECONDS + 120))
while ((SECONDS < deadline)); do
	# Exactly 200: curl -f would also accept a redirect, which runs no checks.
	status=$(curl -s -o /dev/null --max-time 5 -w '%{http_code}' \
		http://localhost:8013/health/readiness/ || true)
	if [ "$status" = 200 ]; then
		echo "/health/readiness/ answered 200"
		exit 0
	fi
	if [ "$(docker inspect -f '{{.State.Running}}' image-smoke)" != "true" ]; then
		break
	fi
	sleep 2
done
docker logs image-smoke
curl -sS --max-time 5 "http://localhost:8013/health/readiness/?format=json" || true
echo
echo "::error::the image exited or did not answer /health/readiness/ with 200 within 120s"
exit 1
