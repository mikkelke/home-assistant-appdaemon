#!/usr/bin/env bash
# Called with the AppDaemon deploy lock held, before transferring the apps.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"
host=mke@10.21.0.5
esphome_repo=/data/esphome
esphome_origin=https://github.com/mikkelke/rooftop-esphome-config.git
checkout=$(mktemp -d)
trap 'rm -rf -- "$checkout"' EXIT

git -C "$checkout" init -q
git -C "$checkout" -c 'core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout=10' \
  fetch -q --upload-pack='sudo -n git-upload-pack' "ssh://$host$esphome_repo" HEAD
git -C "$checkout" checkout -q --detach FETCH_HEAD
base=$(git -C "$checkout" rev-parse HEAD)

python3 scripts/room_display_icons.py --esphome-dir "$checkout"
git -C "$checkout" add -- common/room-display-mdi-glyph.h common/room-display-mdi-glyphs.yaml
if ! git -C "$checkout" diff --cached --quiet; then
  # Keep the generated changes in the ESPHome repository before building them.
  git -C "$checkout" -c "user.name=$(git config user.name)" -c "user.email=$(git config user.email)" \
    commit -qm 'Update room display task icons'
  git -C "$checkout" fetch -q "$esphome_origin" refs/heads/main
  if git -C "$checkout" merge-base --is-ancestor FETCH_HEAD HEAD; then
    git -C "$checkout" -c 'credential.helper=!gh auth git-credential' \
      push "$esphome_origin" HEAD:refs/heads/main
  elif git -C "$checkout" merge-base --is-ancestor "$base" FETCH_HEAD &&
       git -C "$checkout" diff --quiet HEAD FETCH_HEAD; then
    # A previous attempt published this tree but did not install it on the box.
    git -C "$checkout" checkout -q --detach FETCH_HEAD
  else
    echo "ESPHome main changed independently. Sync the rooftop checkout before deploying room icons." >&2
    exit 1
  fi
  expected=$(git -C "$checkout" rev-parse HEAD)

  # The box does not need a GitHub credential. Import only the published commit
  # and refuse to advance its branch if another writer moved it in the meantime.
  git -C "$checkout" branch room-display-icons
  bundle="$checkout/.git/room-display-icons.bundle"
  git -C "$checkout" bundle create "$bundle" room-display-icons "^$base"
  install_commit='
    set -euo pipefail
    cd /data/esphome
    test "$(git symbolic-ref --short HEAD)" = main
    test "$(git rev-parse HEAD)" = "$1"
    git diff --quiet HEAD
    bundle=$(mktemp)
    trap "rm -f -- \"$bundle\"" EXIT
    cat > "$bundle"
    git fetch -q "$bundle" refs/heads/room-display-icons
    test "$(git rev-parse FETCH_HEAD)" = "$2"
    git merge --ff-only FETCH_HEAD
  '
  ssh -o BatchMode=yes "$host" \
    "sudo -n flock /run/lock/esphome-room-display-icons.lock bash -c '$install_commit' -- '$base' '$expected'" < "$bundle"
fi

python3 scripts/room_display_ota.py
