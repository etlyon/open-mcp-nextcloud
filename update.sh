#!/bin/sh
# Installs the latest stable release, and later brings it up to date.
#
#   ./update.sh               take the latest stable release, start it, check it; if it fails, the version before comes back
#   ./update.sh --weekly      do that every week (needs root: it adds one systemd timer)
#   ./update.sh --no-weekly   stop doing that
#
# A release is signed. Its release.txt names the connector, the release, the commit of its files and the digest of its
# image; release.txt.sig signs that with release-key or, during a key transition, release-key.next. Nothing is taken that
# the signature does not name. An installed connector takes stable releases in order so it cannot miss that transition.
# A message for the owner goes to update.log, and to the program ./notify if there is one.
set -eu
APP=nextcloud
PORT=8120
NAME=open-mcp-$APP
cd "$(dirname "$0")"
failure_told=0
connector_stopped=0
files_changed=0
interrupted=0
checkout_was_interrupted=0
failure_line="starting the update"

on_exit() {
  status=$1
  trap - EXIT HUP INT TERM
  [ "$status" -ne 0 ] || return 0
  restarted=""
  if [ "$connector_stopped" -eq 1 ] && [ "$interrupted" -eq 1 ] && [ "$files_changed" -eq 1 ] && [ -e before-update/running ]; then
    if back >/dev/null 2>&1 && works >/dev/null 2>&1; then
      end
      restarted=" The version from before the update was restored and started again."
    fi
  elif [ "$connector_stopped" -eq 1 ] && [ "$files_changed" -eq 0 ]; then
    if start >/dev/null 2>&1; then restarted=" The unchanged connector was started again."; fi
  fi
  if [ "$failure_told" -eq 0 ]; then
    tell "Update stopped at line: $failure_line.$restarted"
  fi
  exit "$status"
}
trap 'on_exit "$?"' EXIT
trap 'interrupted=1; exit 1' HUP INT TERM

main() {
  case "${1:-}" in
    --weekly) weekly ;;
    --no-weekly) no_weekly ;;
    "") exec 9>.update-lock
        flock -n 9 || { echo "Another update is running."; exit 1; }
        if [ -e .git/index.lock ] || [ -L .git/index.lock ]; then checkout_was_interrupted=1; fi
        rm -f .git/index.lock
        update ;;
    *) echo "unknown: $1"; exit 2 ;;
  esac
}

say() {
  echo "$1"
  echo "$(date '+%Y-%m-%d %H:%M') $1" >>update.log || true
}

tell() {
  failure_told=1
  if [ -x ./notify ]; then ./notify "$NAME: $1" || true; fi
  say "$1" || true
}

git_() { git -c safe.directory="$PWD" "$@"; }

set_env() {
  [ ! -L .env ] && { [ ! -e .env ] || [ -f .env ]; } || return 1
  rm -f .env.new
  if [ -e .env ]; then
    cp -p .env .env.new || return
  else
    (umask 077; : >.env.new) || return
  fi
  status=0
  if [ -e .env ]; then
    LC_ALL=C grep -v "^$1=" .env >.env.new || status=$?
  fi
  [ "$status" -le 1 ] || return "$status"
  printf '%s=%s\n' "$1" "$2" >>.env.new && mv .env.new .env
}

# healthz must answer, and /mcp without a sign-in must refuse.
works() {
  n=0
  while [ $n -lt 45 ]; do
    if [ "$(curl --noproxy '*' -s -m 5 "http://127.0.0.1:$PORT/healthz" || true)" = "{\"status\":\"ok\",\"app\":\"$APP\"}" ] &&
       [ "$(curl --noproxy '*' -s -m 10 -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/mcp" || true)" = 401 ]; then
      return 0
    fi
    n=$((n + 1))
    sleep 2
  done
  return 1
}

start() {
  docker compose up -d --no-build --remove-orphans || return
  connector_stopped=0
}

was_running_before() {
  [ ! -f before-update/was-running ] || [ "$(cat before-update/was-running)" = 1 ]
}

restore_running_state() {
  if was_running_before; then start; else connector_stopped=0; fi
}

reload_proxy_between() {
  from=$1 to=$2
  if ! git_ diff --quiet "$from" "$to" -- Caddyfile &&
     [ -n "$(docker compose ps -q caddy 2>/dev/null || true)" ]; then
    docker compose up -d --no-build --force-recreate caddy
  fi
}

stop_connector() {
  docker compose stop -t 300 connector || return
  connector_stopped=1
}

has_existing_install() {
  [ -n "$(docker compose ps -aq connector 2>/dev/null || true)" ] ||
    docker volume inspect "${NAME}_connector-data" >/dev/null 2>&1
}

# before-update holds what an update changes. Its file "running" names the release being put in place: it is written
# after the rest, and .installed naming that same release is what ends the update well.
# Every step can be killed and the next run goes on from there: so "running" goes first when the copy is done with.
end() {
  sync
  rm -f before-update/running
  rm -rf before-update
}

installed() { cat .installed 2>/dev/null || echo none; }

set_installed() {
  echo "$1" >.installed.new
  mv .installed.new .installed
}

# Everything as it was before: the files, the image and the data. The first step that fails ends it, and the copy stays.
back() {
  from=$(git_ rev-parse HEAD) &&
  to=$(cat before-update/commit) &&
  { if was_running_before; then stop_connector || true; else connector_stopped=0; fi; } &&
    rm -f .git/index.lock &&
    git_ checkout -q -f "$to" &&
    files_changed=1 &&
    cp -p before-update/env .env &&
    docker compose create --no-build --force-recreate connector &&
    empty_data &&
    docker compose cp before-update/data/. connector:/data/ &&
    restore_running_state &&
    reload_proxy_between "$from" "$to"
}

# Only this connector's own volume, through its own image.
empty_data() {
  docker compose run --rm --no-deps -T --entrypoint sh connector -c 'find /data -mindepth 1 -delete'
}

# Leaves .release.txt behind only when the key of this folder signed it for this connector and this release.
signed() {
  rm -f .release.txt .release.txt.sig
  command -v ssh-keygen >/dev/null || { tell "ssh-keygen is missing (it comes with OpenSSH). Nothing was changed."; exit 1; }
  for file in release.txt release.txt.sig; do
    curl -fsSL -m 60 --max-filesize 65536 -o ".$file" "$releases/download/$1/$file" || { tell "Release $1 has no signature that can be read ($file). Nothing was changed."; exit 1; }
  done
  if ! ssh-keygen -Y verify -f release-key -I release -n open-mcp-release -s .release.txt.sig <.release.txt >/dev/null 2>&1 &&
    { [ ! -f release-key.next ] || ! ssh-keygen -Y verify -f release-key.next -I release -n open-mcp-release -s .release.txt.sig <.release.txt >/dev/null 2>&1; }; then
    tell "The signature of release $1 is wrong, or this installation missed a signing-key transition. Nothing was changed."
    exit 1
  fi
  repository=$(echo "$origin" | awk -F/ '{print tolower($(NF-1) "/" $NF)}')
  case $origin in https://github.com/*) registry='ghcr\.io' ;; *) registry='[a-z0-9.:-]+' ;; esac
  if [ "$(wc -l <.release.txt)" -ne 3 ] || [ "$(sed -n 1p .release.txt)" != "$NAME $1" ] ||
    ! sed -n 2p .release.txt | grep -Eqx 'commit [0-9a-f]{40}' ||
    ! sed -n 3p .release.txt | grep -Eqx "image $registry/$repository@sha256:[0-9a-f]{64}"; then
    tell "What release $1 signs is not this release of this connector. Nothing was changed."
    exit 1
  fi
}

update() {
  [ -f connector.toml ] || { echo "First copy config.example.toml to connector.toml and set public_url."; exit 1; }
  architecture=$(uname -m 2>/dev/null || true)
  if [ "$architecture" != x86_64 ] && [ "$architecture" != amd64 ]; then
    tell "This published connector image needs an x86-64 (amd64) Linux server. Nothing was changed."
    exit 1
  fi
  [ ! -L .env ] && { [ ! -e .env ] || [ -f .env ]; } || {
    tell ".env must be a regular file in this folder. Nothing was changed."
    exit 1
  }
  if [ -e before-update/running ] && [ "$(cat before-update/running)" != "$(installed)" ]; then
    if [ "$checkout_was_interrupted" -eq 0 ] && ! git_ diff --quiet HEAD; then
      tell "Files of this folder were changed by hand after the update stopped, so they were kept. The copy of the earlier data is in before-update."
      exit 1
    fi
    say "The last update did not finish: going back first."
    back || { tell "Going back to $(installed) did not work. The copy of its data is in before-update. Look at: docker compose logs"; exit 1; }
    end
  elif [ -e before-update ]; then
    restore_running_state || tell "$(installed) does not return to its earlier state. Look at: docker compose logs"
    end
  fi
  origin=$(git_ remote get-url origin)
  origin=${origin%.git}
  releases=$origin/releases
  latest=$(curl -fsSL -m 60 -o /dev/null -w '%{url_effective}' "$releases/latest") || { tell "The latest release cannot be read."; exit 1; }
  tag=${latest##*/}
  echo "$tag" | grep -Eqx 'v[0-9]+\.[0-9]+\.[0-9]+' || { tell "No stable release was found."; exit 1; }
  now=$(installed)
  if [ "$now" = "$tag" ]; then say "$tag is the latest stable release; nothing to do."; return; fi
  if [ "$now" != none ] && [ "$(printf '%s\n%s\n' "$now" "$tag" | sort -V | tail -1)" = "$now" ]; then
    say "$now is newer than the latest stable release $tag; nothing to do."
    return
  fi
  failed_tag=$(cat .failed 2>/dev/null || true)
  latest_tag=$tag
  if [ "$now" != none ]; then
    stable_tags=$(git_ ls-remote --tags --refs origin) || { tell "The stable release list cannot be read. Nothing was changed."; exit 1; }
    for candidate in $(printf '%s\n' "$stable_tags" | sed -n 's|^[^[:space:]]\{1,\}[[:space:]]\{1,\}refs/tags/\(v[0-9]\+\.[0-9]\+\.[0-9]\+\)$|\1|p' | sort -Vu); do
      if [ "$candidate" != "$now" ] && [ "$candidate" != "$failed_tag" ] &&
        [ "$(printf '%s\n%s\n' "$now" "$candidate" | sort -V | tail -1)" = "$candidate" ] &&
        [ "$(printf '%s\n%s\n' "$candidate" "$latest_tag" | sort -V | tail -1)" = "$latest_tag" ]; then
        tag=$candidate
        break
      fi
    done
    if [ "$tag" != "$latest_tag" ]; then
      say "Taking signed release $tag first so this installation follows every signing-key transition; $latest_tag follows on a later check."
    fi
  fi
  if [ "$failed_tag" = "$tag" ]; then
    say "$tag failed its check before: waiting for the next release (to try it again: rm .failed)."
    return
  fi
  signed "$tag"
  image=$(sed -n 's/^image //p' .release.txt)
  commit=$(sed -n 's/^commit //p' .release.txt)
  git_ fetch -q --no-tags origin "refs/tags/$tag" || { tell "The files of $tag cannot be fetched. Nothing was changed."; exit 1; }
  if [ "$(git_ rev-parse 'FETCH_HEAD^{commit}')" != "$commit" ]; then
    tell "The files of $tag are not the signed ones. Nothing was changed."
    exit 1
  fi
  adopting=0
  if [ "$now" = none ] && has_existing_install; then adopting=1; fi
  if { [ "$now" != none ] || [ "$adopting" -eq 1 ]; } && ! git_ diff --quiet HEAD; then
    tell "Files of this folder were changed by hand (see: git status), so $tag was not taken. Own settings belong in .env, connector.toml and compose.override.yaml."
    exit 1
  fi
  checkout_problem=$(git_ read-tree -m -u -n HEAD "$commit" 2>&1) || {
    tell "The files of $tag would replace an untracked path, so nothing was changed. Git said: $checkout_problem"
    exit 1
  }
  next_compose=$(git_ rev-parse --git-path open-mcp-next-compose)
  rm -f "$next_compose"
  if ! git_ show "$commit:compose.yaml" >"$next_compose"; then
    rm -f "$next_compose"
    tell "The signed Compose file of $tag cannot be read. Nothing was changed."
    exit 1
  fi
  if ! IMAGE="$image" docker compose --project-directory "$PWD" -f "$next_compose" --profile '*' pull; then
    rm -f "$next_compose"
    tell "The images of $tag cannot be fetched. Nothing was changed."
    exit 1
  fi
  rm -f "$next_compose"

  if [ "$now" = none ] && [ "$adopting" -eq 0 ]; then
    failure_line="putting the first signed files in place"
    git_ checkout -q "$commit" || { tell "The files of $tag cannot be put in place."; exit 1; }
    files_changed=1
    set_env IMAGE "$image"
    if start && works; then
      set_installed "$tag"
      say "Installed $tag."
      return
    fi
    if docker compose stop -t 300; then connector_stopped=1; fi
    tell "$tag was installed but does not answer. It is stopped. See: docker compose logs"
    exit 1
  fi

  failure_line="creating the before-update copy"
  mkdir -m 700 before-update
  mkdir -m 700 before-update/data
  if [ -n "$(docker compose ps -q connector 2>/dev/null || true)" ] ||
     [ -z "$(docker compose ps -aq connector 2>/dev/null || true)" ]; then echo 1 >before-update/was-running; else echo 0 >before-update/was-running; fi
  git_ rev-parse HEAD >before-update/commit
  cp -p .env before-update/env
  if [ "$adopting" -eq 1 ] && [ -z "$(docker compose ps -aq connector 2>/dev/null || true)" ]; then
    docker compose create --no-build connector || {
      end
      tell "The existing data could not be opened before $tag. Nothing was changed."
      exit 1
    }
  fi
  if was_running_before && ! stop_connector; then
    restore_running_state || true
    end
    tell "The data could not be copied aside before $tag. $now goes on."
    exit 1
  fi
  if ! docker compose cp connector:/data/. before-update/data/; then
    restore_running_state || true
    end
    tell "The data could not be copied aside before $tag. $now goes on."
    exit 1
  fi
  failure_line="syncing the before-update copy"
  sync
  echo "$tag" >before-update/running
  failure_line="putting the signed files in place"
  release_started=0
  left_stopped=0
  if git_ checkout -q "$commit" && files_changed=1 && set_env IMAGE "$image" &&
    { if was_running_before; then start && release_started=1 && reload_proxy_between "$(cat before-update/commit)" "$commit" && works;
      else start && release_started=1 && reload_proxy_between "$(cat before-update/commit)" "$commit" && works && stop_connector && left_stopped=1; fi; }; then
    set_installed "$tag"
    end
    rm -f .failed
    if [ "$left_stopped" -eq 1 ]; then say "Updated from $now to $tag and left the connector stopped as it was."
    else say "Updated from $now to $tag."; fi
    if [ "$tag" != "$latest_tag" ]; then update; fi
    return
  fi
  if [ "$release_started" -eq 1 ]; then echo "$tag" >.failed; fi
  failure_line="restoring the version from before the update"
  if was_running_before; then restored_was_running=1; else restored_was_running=0; fi
  if back && { [ "$restored_was_running" -eq 0 ] || works; }; then
    end
    if [ "$restored_was_running" -eq 1 ]; then
      tell "The update to $tag failed its check. $now is back and answers."
    else
      tell "The update to $tag failed. $now is back and stopped as it was."
    fi
    if [ "$tag" != "$latest_tag" ]; then update; return; fi
  else
    tell "The update to $tag failed, and $now does not answer either. The copy of its data is in before-update. Look at: docker compose logs"
  fi
  exit 1
}

weekly() {
  for control in . update.sh .git; do
    if [ -L "$control" ] || [ "$(stat -c %u "$control" 2>/dev/null || echo not-root)" != 0 ]; then
      tell "The update folder, update.sh and .git must be owned by root before the weekly check is installed."
      exit 1
    fi
  done
  cat >"/etc/systemd/system/$NAME-update.service" <<EOF
[Unit]
Description=Bring $NAME to the latest stable release
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart="$PWD/update.sh"
EOF
  cat >"/etc/systemd/system/$NAME-update.timer" <<EOF
[Unit]
Description=Weekly check of $NAME

[Timer]
OnBootSec=5min
OnCalendar=weekly
RandomizedDelaySec=12h
Persistent=true

[Install]
WantedBy=timers.target
EOF
  chmod 644 "/etc/systemd/system/$NAME-update.service" "/etc/systemd/system/$NAME-update.timer"
  systemctl daemon-reload
  systemctl enable -q --now "$NAME-update.timer"
  say "It will look for a newer stable release every week."
}

no_weekly() {
  systemctl disable -q --now "$NAME-update.timer" 2>/dev/null || true
  rm -f "/etc/systemd/system/$NAME-update.service" "/etc/systemd/system/$NAME-update.timer"
  systemctl daemon-reload
  say "The weekly check is off."
}

main "$@"
exit 0
