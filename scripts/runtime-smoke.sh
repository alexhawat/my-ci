#!/usr/bin/env bash
# Only on an exclusive, single-job VM. Never relay child output to Actions.
set +x
set -euo pipefail
umask 077
credential=${SMOKE_TOKEN:-}
unset SMOKE_TOKEN
stage=credential
trap 'echo "FAIL $stage"' ERR
[[ -n $credential && $credential != *[[:space:]]* ]]

stage=workspace
mkdir runtime
# Compose interpolates the dashboard login even for a worker-only invocation.
export LOCALCI_TAILSCALE_LOGIN=fixture@example.com
export DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT
project="runtime-smoke-$$"
compose=(docker compose --env-file /dev/null -f compose.yaml -p "$project")
owned=false

# Keep stdout and stderr private even for builds, errors and teardown.
bounded() {
    timeout -k 10s "$@" >/dev/null 2>&1
}

cleanup() {
    local status=$? ids
    trap - EXIT ERR
    trap '' INT TERM
    set +e
    if (( status )); then echo "FAIL $stage"; fi
    if $owned; then
        bounded 60s "${compose[@]}" down --volumes --remove-orphans || status=1
        # The executor creates sibling resources outside the Compose project.
        ids=$(timeout -k 5s 15s docker ps -aq --filter label=localci.worker=true 2>/dev/null) || status=1
        if [[ -n $ids ]]; then
            echo "$ids" | xargs timeout -k 5s 30s docker rm -fv >/dev/null 2>&1 || status=1
        fi
        ids=$(timeout -k 5s 15s docker network ls -q --filter label=localci.worker=true 2>/dev/null) || status=1
        if [[ -n $ids ]]; then
            echo "$ids" | xargs timeout -k 5s 30s docker network rm >/dev/null 2>&1 || status=1
        fi
    fi
    rm -f runtime/github-token runtime/runner-image.tar || status=1
    rmdir runtime || status=1
    if (( status )); then echo 'FAIL runtime smoke or cleanup'; else echo 'PASS cleanup'; fi
    exit "$status"
}
trap - ERR
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

stage=Docker
bounded 30s docker info
bounded 30s docker compose version
stage=exclusive-daemon
containers=$(timeout -k 5s 15s docker ps -aq 2>/dev/null)
networks=$(timeout -k 5s 15s docker network ls -q --filter label=localci.worker=true 2>/dev/null)
[[ -z $containers && -z $networks ]]
owned=true

stage=build
bounded 35m "${compose[@]}" --profile build build worker worker-image jobs-image
bounded 5m docker image save -o runtime/runner-image.tar localci-jobs:1
touch runtime/github-token
stage=act
bounded 30s docker run --rm --entrypoint act localci-worker:1 --version
for runtime in --privileged --runtime=sysbox-runc; do
    stage="nested Docker $runtime"
    bounded 2m docker run --rm --label localci.worker=true "$runtime" --entrypoint sh localci-worker:1 -ec '
        dockerd --host=unix:///var/run/docker.sock &
        until docker info; do sleep 1; done'
    echo "PASS $stage"
done

for stage in smoke_parallel.py smoke_sysbox.py; do
    bounded 15m "${compose[@]}" run --rm --no-deps -T worker python "$stage"
    echo "PASS $stage"
done

# Supply only the two authenticated cases via stdin, never argv or Docker env.
for stage in smoke.py smoke_artifacts.py; do
    # Expand the path and script argument inside the worker.
    # shellcheck disable=SC2016
    bounded 15m "${compose[@]}" run --rm --no-deps -T -e LOCALCI_SMOKE_GH_AUTH=1 \
        -e LOCALCI_TOKEN_FILE=/dev/shm/smoke-token worker sh -ec \
        'umask 077; cat > "$LOCALCI_TOKEN_FILE"; exec python "$1"' smoke "$stage" <<<"$credential"
    echo "PASS $stage"
done
