#!/usr/bin/env bash
# Smoke-test a built production image against postgres and redis on localhost,
# then load its bundles in a browser (smoke_bundles.py, which needs
# `uv run --only-group browser-smoke playwright install chromium`).
# Usage: smoke-image.sh <image>
# It leaves a superuser in the database, so point it at a throwaway one.
# CONTAINER_ENV holds the container's environment as a JSON object. REDIS_URL is
# separate because the readiness check needs it and the shared CI env does not set it.
set -euo pipefail

image="$1"
env_file="$(mktemp)"
cleanup() {
	docker rm -f image-smoke >/dev/null 2>&1 || true
	docker volume rm -f image-smoke-static >/dev/null 2>&1 || true
	rm -f "$env_file"
}
trap cleanup EXIT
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

static_volume="type=volume,source=image-smoke-static,destination=/src/staticfiles"
# Production's collectstatic init container writes to an emptyDir at STATIC_ROOT.
run --user root --mount "$static_volume" "$image" chmod 1777 /src/staticfiles
run --mount "$static_volume" "$image" python manage.py collectstatic --noinput

# nginx serves /static in production. Here granian does, from the same files.
docker run -d --name image-smoke --network host --env-file "$env_file" \
	--mount "$static_volume" --env GRANIAN_STATIC_PATH_MOUNT=/src/staticfiles "$image"
ready=
deadline=$((SECONDS + 120))
while ((SECONDS < deadline)); do
	# Exactly 200: curl -f would also accept a redirect, which runs no checks.
	status=$(curl -s -o /dev/null --max-time 5 -w '%{http_code}' \
		http://localhost:8013/health/readiness/ || true)
	if [ "$status" = 200 ]; then
		echo "/health/readiness/ answered 200"
		ready=1
		break
	fi
	if [ "$(docker inspect -f '{{.State.Running}}' image-smoke)" != "true" ]; then
		break
	fi
	sleep 2
done
if [ -z "$ready" ]; then
	docker logs image-smoke
	curl -sS --max-time 5 "http://localhost:8013/health/readiness/?format=json" || true
	echo
	echo "::error::the image exited or did not answer /health/readiness/ with 200 within 120s"
	exit 1
fi

# A new user each run, so a second run on the same database works.
SMOKE_USERNAME="bundle-smoke-$(openssl rand -hex 4)"
SMOKE_PASSWORD="$(openssl rand -hex 16)"
export SMOKE_USERNAME SMOKE_PASSWORD
# Playwright's errors can quote the value it was filling in.
if [ -n "${GITHUB_ACTIONS:-}" ]; then
	echo "::add-mask::$SMOKE_PASSWORD"
fi
run --env DJANGO_SUPERUSER_PASSWORD="$SMOKE_PASSWORD" "$image" \
	python manage.py createsuperuser --noinput \
	--username "$SMOKE_USERNAME" --email "$SMOKE_USERNAME@example.com" --name "Bundle Smoke"
if ! uv run --only-group browser-smoke \
	python scripts/test/smoke_bundles.py http://localhost:8013; then
	docker logs image-smoke
	echo "::error::a built bundle did not load or mount in the browser"
	exit 1
fi
