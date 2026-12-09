#!/usr/bin/env bash
# Run a long production (or staging) job in its own container, never inside web.
#
# A job started with `docker exec` inside the serving web container shares that
# container's 1 GiB memory budget with gunicorn and dies with it: every rolling
# deploy stops the old web container, and its exec'd processes are SIGKILLed
# (exit 137). This runner starts a separate, labelled container from the exact
# image and runtime environment of the currently serving web container, on the
# same network, with its own memory/CPU budget and no proxy route. A deploy
# replaces web and leaves the job running.
#
# Usage (from a workstation with `ssh contabo-a`):
#   deploy/oneoff.sh run --name eventbrite-registrants \
#       [--target production|staging] [--input ~/prod/dtc-data/x.json ...] \
#       [--memory 2g] [--cpus 2] [--session <agent-session-id>] [--follow] \
#       -- python scripts/prod/import_event_registrants.py --deployment-target ...
#   deploy/oneoff.sh status
#   deploy/oneoff.sh logs <job>        # follow the job's output.log
#
# Each --input is copied to the host and mounted read-only at
# /oneoff/input/<basename>; refer to it by that path in the command.
# The job's output and exit code are kept on the host in
# /data/website-oneoff/<job>/out/{output.log,exit_code}. The runtime environment is
# copied in memory (never written to disk, never printed).
set -euo pipefail

HOST="${ONEOFF_HOST:-contabo-a}"
ROOT_DIR=/data/website-oneoff
PRODUCTION_PREFIX=nax9srpks6z7w1jgpebiuwuo-
STAGING_PREFIX=web-wodajblzizrjunwme3ossav3-

usage() {
  sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-64}"
}

remote() {
  # The remote side runs as root because the docker socket is root-only.
  # ssh joins its arguments into one remote shell line, so quote each one:
  # an unquoted `;` in a job command would otherwise run on the host.
  local quoted=""
  [ $# -eq 0 ] || quoted="$(printf '%q ' "$@")"
  ssh -o BatchMode=yes "$HOST" "sudo -n bash -s -- ${quoted}"
}

cmd_status() {
  remote <<'REMOTE'
set -euo pipefail
docker ps -a --filter label=website.oneoff=true \
  --format 'table {{.Names}}\t{{.Status}}\t{{.Label "website.oneoff.target"}}\t{{.Label "agent.session"}}'
echo
for dir in /data/website-oneoff/*/; do
  [ -d "$dir" ] || continue
  job="$(basename "$dir")"
  if [ -f "$dir/out/exit_code" ]; then
    echo "$job: finished, exit $(cat "$dir/out/exit_code")"
  elif docker inspect "$job" >/dev/null 2>&1; then
    echo "$job: running"
  else
    echo "$job: no exit code and no container (killed or never started)"
  fi
done
REMOTE
}

cmd_logs() {
  [ $# -eq 1 ] || usage
  case "$1" in *[!A-Za-z0-9-]*|"") echo "invalid job name" >&2; exit 64 ;; esac
  ssh -o BatchMode=yes -t "$HOST" sudo -n tail -n 200 -F "$ROOT_DIR/$1/out/output.log"
}

cmd_run() {
  local name="" target=production memory=2g cpus=2 follow=0
  local session="${AGENT_SESSION:-manual}"
  local inputs=()
  while [ $# -gt 0 ]; do
    case "$1" in
      --name) name="$2"; shift 2 ;;
      --target) target="$2"; shift 2 ;;
      --input) inputs+=("$2"); shift 2 ;;
      --memory) memory="$2"; shift 2 ;;
      --cpus) cpus="$2"; shift 2 ;;
      --session) session="$2"; shift 2 ;;
      --follow) follow=1; shift ;;
      --) shift; break ;;
      *) echo "unknown option: $1" >&2; usage ;;
    esac
  done
  [ $# -gt 0 ] || { echo "missing command after --" >&2; usage; }
  case "$name" in *[!a-z0-9-]*|"") echo "--name must be [a-z0-9-]+" >&2; exit 64 ;; esac
  case "$session" in *[!A-Za-z0-9._-]*|"") echo "--session must be [A-Za-z0-9._-]+" >&2; exit 64 ;; esac
  case "$memory" in *[!0-9kmgKMG]*|"") echo "invalid --memory" >&2; exit 64 ;; esac
  case "$cpus" in *[!0-9.]*|"") echo "invalid --cpus" >&2; exit 64 ;; esac
  local prefix
  case "$target" in
    production) prefix="$PRODUCTION_PREFIX" ;;
    staging) prefix="$STAGING_PREFIX" ;;
    *) echo "--target must be production or staging" >&2; exit 64 ;;
  esac

  local job
  job="website-oneoff-${name}-$(date -u +%Y%m%dT%H%M%SZ)"
  local upload=""
  if [ ${#inputs[@]} -gt 0 ]; then
    upload="website-oneoff-upload/${job}"
    ssh -o BatchMode=yes "$HOST" "mkdir -p $(printf '%q' "$upload")"
    rsync -a -- "${inputs[@]}" "$HOST:$upload/"
  fi

  remote "$job" "$prefix" "$target" "$memory" "$cpus" "$session" "$upload" "$@" <<'REMOTE'
set -euo pipefail
job="$1" prefix="$2" target="$3" memory="$4" cpus="$5" session="$6" upload="$7"
shift 7
work="/data/website-oneoff/$job"

source_container="$(docker ps --filter "name=^${prefix}" --filter health=healthy \
  --format '{{.CreatedAt}}\t{{.Names}}' | sort -r | head -n 1 | cut -f2)"
if [ -z "$source_container" ]; then
  echo "no healthy ${target} web container (name prefix ${prefix})" >&2
  exit 69
fi
image="$(docker inspect -f '{{.Config.Image}}' "$source_container")"
network="$(docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "$source_container" | awk '{print $1}')"

install -d -m 755 /data/website-oneoff
install -d -m 750 -o 10001 -g 10001 "$work" "$work/out"
mounts=(--mount "type=bind,source=$work/out,target=/oneoff/out")
if [ -n "$upload" ]; then
  # The upload went to the SSH user's home; move it under the job directory.
  mv "$(getent passwd "${SUDO_USER:-root}" | cut -d: -f6)/$upload" "$work/input"
  chown -R root:10001 "$work/input"
  chmod -R u=rwX,g=rX,o= "$work/input"
  mounts+=(--mount "type=bind,source=$work/input,target=/oneoff/input,readonly")
fi
# Jobs that write durable media (the course repository importer saves lesson
# assets to default_storage) need web's MEDIA_ROOT volume, or they fail on a
# read-only path. Share exactly that bind mount and nothing else of web's.
media_root="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$source_container" \
  | sed -n 's/^MEDIA_ROOT=//p' | head -n 1)"
if [ -n "$media_root" ]; then
  while IFS=$'\t' read -r mount_type mount_source mount_target; do
    if [ "$mount_type" = bind ] && [ "$mount_target" = "$media_root" ]; then
      mounts+=(--mount "type=bind,source=$mount_source,target=$mount_target")
    fi
  done < <(docker inspect -f '{{range .Mounts}}{{printf "%s\t%s\t%s\n" .Type .Source .Destination}}{{end}}' "$source_container")
fi

# Copy the serving container's runtime environment through this shell's
# environment (NUL-separated, so multi-line values survive), then pass each
# variable by name. No value reaches argv, disk or output. Container-specific
# variables (readiness agent, gunicorn flags, hostname) are dropped.
env_names=()
while IFS= read -r -d '' pair; do
  key="${pair%%=*}"
  case "$key" in
    ROLLING_*|GUNICORN_CMD_ARGS|HOSTNAME|HOME|PATH) continue ;;
  esac
  export "$pair"
  env_names+=(--env "$key")
done < <(docker inspect -f '{{range .Config.Env}}{{printf "%s\x00" .}}{{end}}' "$source_container")

# The wrapper streams the job's output to docker logs (shipped to the log
# store) and to output.log, and records the exit code for `status`.
wrapper='
import subprocess, sys
with open("/oneoff/out/output.log", "ab", buffering=0) as log:
    proc = subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for line in proc.stdout:
        sys.stdout.buffer.write(line); sys.stdout.flush(); log.write(line)
    code = proc.wait()
with open("/oneoff/out/exit_code", "w") as handle:
    handle.write(f"{code}\n")
sys.exit(code)
'

docker run --detach --rm \
  --name "$job" \
  --label website.oneoff=true \
  --label "website.oneoff.target=$target" \
  --label "website.oneoff.source=$source_container" \
  --label "agent.session=$session" \
  --label traefik.enable=false \
  --network "$network" \
  --memory "$memory" --memory-swap "$memory" \
  --cpus "$cpus" --cpu-shares 512 \
  --stop-timeout 60 \
  "${env_names[@]}" \
  "${mounts[@]}" \
  --entrypoint python \
  "$image" -c "$wrapper" "$@" >/dev/null

echo "started $job"
echo "  image:  $image (from $source_container)"
echo "  limits: memory $memory (no swap), cpus $cpus"
echo "  output: $work/out/output.log (deploy/oneoff.sh logs $job)"
REMOTE

  if [ "$follow" = 1 ]; then
    cmd_logs "$job"
  fi
}

case "${1:-}" in
  run) shift; cmd_run "$@" ;;
  status) shift; cmd_status ;;
  logs) shift; cmd_logs "$@" ;;
  -h|--help|help) usage 0 ;;
  *) usage ;;
esac
