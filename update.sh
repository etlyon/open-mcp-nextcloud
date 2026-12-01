#!/bin/sh
# Installs the latest stable release, and later brings it up to date.
#
#   ./update.sh               take the latest stable release, start it, check it; if it fails, the version before comes back
#   ./update.sh --weekly      do that every week (needs root: it adds one systemd timer)
#   ./update.sh --no-weekly   stop doing that
#
# A release is signed. Its release.txt names the connector, the release, the commit of its files and the digest of its
# image; release.txt.sig signs that with the key of the file release-key. Nothing is taken that the signature does not name.
# A message for the owner goes to update.log, and to the program ./notify if there is one.
set -eu
APP=nextcloud
PORT=8120
NAME=open-mcp-$APP
cd "$(dirname "$0")"

main() {
  case "${1:-}" in
    --weekly) weekly ;;
    --no-weekly) no_weekly ;;
    "") exec 9>.update-lock
        flock -n 9 || { echo "Another update is running."; exit 1; }
        update ;;
    *) echo "unknown: $1"; exit 2 ;;
  esac
}

say() {
  echo "$1"
  echo "$(date '+%Y-%m-%d %H:%M') $1" >>update.log
}

tell() {
  say "$1"
  if [ -x ./notify ]; then ./notify "$NAME: $1" || true; fi
}

git_() { git -c safe.directory="$PWD" "$@"; }

set_env() {
  touch .env
  { grep -v "^$1=" .env || true; echo "$1=$2"; } >.env.new
  mv .env.new .env
}

# healthz must answer, and /mcp without a sign-in must refuse.
works() {
  n=0
  while [ $n -lt 45 ]; do
    if [ "$(curl -s -m 5 "http://127.0.0.1:$PORT/healthz" || true)" = "{\"status\":\"ok\",\"app\":\"$APP\"}" ]; then
      [ "$(curl -s -m 10 -o /dev/null -w '%{http_code}' -X POST "http://127.0.0.1:$PORT/mcp" || true)" = 401 ]
      return
    fi
    n=$((n + 1))
    sleep 2
  done
  return 1
}

start() { docker compose up -d --no-build --remove-orphans; }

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
  { docker compose stop connector || true; } &&
    rm -f .git/index.lock &&
    git_ checkout -q -f "$(cat before-update/commit)" &&
    cp -p before-update/env .env &&
    docker compose create --no-build --force-recreate connector &&
    empty_data &&
    docker cp -a before-update/data/. "$(docker compose ps -aq connector):/data/" &&
    start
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
  ssh-keygen -Y verify -f release-key -I release -n open-mcp-release -s .release.txt.sig <.release.txt >/dev/null 2>&1 || { tell "The signature of release $1 is wrong. Nothing was changed."; exit 1; }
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
  if [ -e before-update/running ] && [ "$(cat before-update/running)" != "$(installed)" ]; then
    say "The last update did not finish: going back first."
    back || { tell "Going back to $(installed) did not work. The copy of its data is in before-update. Look at: docker compose logs"; exit 1; }
    end
  elif [ -e before-update ]; then
    start || tell "$(installed) does not start. Look at: docker compose logs"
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
  if [ "$(cat .failed 2>/dev/null || true)" = "$tag" ]; then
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
  docker pull -q "$image" >/dev/null || { tell "The image of $tag cannot be fetched. Nothing was changed."; exit 1; }

  if [ "$now" = none ]; then
    git_ checkout -q "$commit" || { tell "The files of $tag cannot be put in place."; exit 1; }
    set_env IMAGE "$image"
    if start && works; then
      set_installed "$tag"
      say "Installed $tag."
      return
    fi
    docker compose stop || true
    tell "$tag was installed but does not answer. It is stopped. See: docker compose logs"
    exit 1
  fi

  if ! git_ diff --quiet HEAD; then
    tell "Files of this folder were changed by hand (see: git status), so $tag was not taken. Own settings belong in .env, connector.toml and compose.override.yaml."
    exit 1
  fi
  mkdir -m 700 before-update
  git_ rev-parse HEAD >before-update/commit
  cp -p .env before-update/env
  if ! docker compose stop connector || ! docker cp -a "$(docker compose ps -aq connector):/data" before-update/data; then
    start || true
    end
    tell "The data could not be copied aside before $tag. $now goes on."
    exit 1
  fi
  sync
  echo "$tag" >before-update/running
  if git_ checkout -q "$commit" && set_env IMAGE "$image" && start && works; then
    set_installed "$tag"
    end
    rm -f .failed
    say "Updated from $now to $tag."
    return
  fi
  echo "$tag" >.failed
  if back && works; then
    end
    tell "The update to $tag failed its check. $now is back and answers."
  else
    tell "The update to $tag failed, and $now does not answer either. The copy of its data is in before-update. Look at: docker compose logs"
  fi
  exit 1
}

weekly() {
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
