#!/usr/bin/env bash
#
# ROVER — one-shot repository installer for Linux, macOS and
# Android/Termux. It downloads/clones the repository when needed, then
# delegates the actual environment setup to the canonical setup.sh.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/trmv2007-bot/rover-agent-free/main/install.sh -o /tmp/rover-install.sh
#   bash /tmp/rover-install.sh
#
# Optional environment variables:
#   ROVER_INSTALL_DIR   target directory (default: ~/rover-agent-free)
#   ROVER_REF           branch/tag (default: main)
#   ROVER_REPO          repository URL (default: the upstream on GitHub)
#
set -Eeuo pipefail

# ROVER_* first, then rover_*, then the rover_* names an older profile still exports.
REPO="${ROVER_REPO:-${rover_REPO:-${rover_REPO:-https://github.com/trmv2007-bot/rover-agent-free}}}"
REF="${ROVER_REF:-${rover_REF:-${rover_REF:-main}}}"
DEST="${ROVER_INSTALL_DIR:-${rover_INSTALL_DIR:-${rover_INSTALL_DIR:-$HOME/rover-agent-free}}}"

# A mirror may be given either as a web URL or as a Git clone URL; the archive
# fallback below always wants the web form, so the suffix is added once here.
CLONE_URL="$REPO"
case "$CLONE_URL" in
  *.git) ;;
  *) CLONE_URL="$REPO.git" ;;
esac

say() { printf '[ROVER] %s\n' "$*"; }
fail() { printf '[ROVER][FAIL] %s\n' "$*" >&2; exit 1; }

is_shallow() {
  [ "$(git -C "$DEST" rev-parse --is-shallow-repository 2>/dev/null)" = "true" ]
}

changed_paths() {
  git -C "$DEST" status --porcelain --untracked-files=no 2>/dev/null | cut -c4-
}

format_paths() {
  shown="$(printf '%s\n' "$1" | head -n 8 | paste -sd ', ' -)"
  total="$(printf '%s\n' "$1" | wc -l | tr -d ' ')"
  if [ "$total" -gt 8 ]; then
    printf '%s (+%s more)' "$shown" "$((total - 8))"
  else
    printf '%s' "$shown"
  fi
}

# The update path's contract, the same one install.ps1 implements: a checkout
# installed once must be updatable later, whether or not it was cloned shallow.
# The fresh clone stays depth 1 — a good network should not pay for a full
# history at install time — and this function deepens only far enough to find
# the common ancestor, so one update costs a few dozen commits, not the whole
# repository. `git pull --ff-only` used to be the update: on a shallow clone the
# fetched tip is grafted parentless, the local HEAD is never its ancestor, and
# the installer reported "local/diverged changes" for a clean checkout.
update_checkout() {
  command -v git >/dev/null 2>&1 || fail "Git is required to update an existing checkout."
  say "Updating existing checkout: $DEST"

  if is_shallow; then
    git -C "$DEST" fetch --depth 1 origin "$REF" || fail "Git fetch failed."
  else
    git -C "$DEST" fetch origin "$REF" || fail "Git fetch failed."
  fi

  head="$(git -C "$DEST" rev-parse HEAD)" || fail "Could not read the checkout's commit id."
  target="$(git -C "$DEST" rev-parse FETCH_HEAD)" || fail "Could not read origin/$REF's commit id."
  if [ "$head" = "$target" ]; then
    say "Already up to date at $(printf '%s' "$head" | cut -c1-7)."
    return 0
  fi

  # A local edit is named before anything is checked out over it, so the failure
  # says "history.txt", not the checkout's own message about being in the way.
  dirty="$(changed_paths || true)"
  if [ -n "$dirty" ]; then
    fail "Existing checkout has local changes to: $(format_paths "$dirty"). Commit, stash, or revert them, then re-run."
  fi

  if git -C "$DEST" rev-parse --verify --quiet "refs/heads/$REF" >/dev/null 2>&1; then
    git -C "$DEST" checkout -q "$REF" || fail "Could not select ref $REF."
  else
    git -C "$DEST" checkout -q -B "$REF" HEAD || fail "Could not select ref $REF."
  fi

  if ! git -C "$DEST" merge-base --is-ancestor HEAD FETCH_HEAD 2>/dev/null; then
    if is_shallow; then
      for depth in 64 256 1024 4096; do
        say "Shallow checkout: extending history by $depth commits to find the common ancestor"
        git -C "$DEST" fetch --deepen="$depth" origin "$REF" || break
        if git -C "$DEST" merge-base --is-ancestor HEAD FETCH_HEAD 2>/dev/null; then
          break
        fi
        if ! is_shallow; then
          break
        fi
      done
      if ! git -C "$DEST" merge-base --is-ancestor HEAD FETCH_HEAD 2>/dev/null && is_shallow; then
        git -C "$DEST" fetch --unshallow origin "$REF" || fail "Git fetch failed."
      fi
    fi
  fi

  if git -C "$DEST" merge-base --is-ancestor HEAD FETCH_HEAD 2>/dev/null; then
    git -C "$DEST" merge --ff-only FETCH_HEAD || fail "Could not fast-forward the checkout to origin/$REF."
    say "Updated to $(git -C "$DEST" rev-parse HEAD | cut -c1-7)."
    return 0
  fi

  commits="$(git -C "$DEST" log --oneline --no-decorate -n 5 HEAD --not FETCH_HEAD 2>/dev/null || true)"
  if [ -n "$commits" ]; then
    fail "Existing checkout has local commits not in origin/$REF ($(printf '%s\n' "$commits" | paste -sd ';' -)). Rebase them onto origin/$REF, or move them aside, then re-run."
  fi
  fail "Existing checkout does not share history with origin/$REF. Move it aside and clone again, then re-run."
}

[ -n "${HOME:-}" ] || fail "HOME is not set."

if [ -d "$DEST/.git" ]; then
  update_checkout
elif [ -e "$DEST" ]; then
  fail "Install directory already exists but is not a Git checkout: $DEST. Use setup.sh there, or choose another ROVER_INSTALL_DIR."
else
  mkdir -p "$(dirname "$DEST")"
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT

  if command -v git >/dev/null 2>&1; then
    say "Cloning ROVER into $DEST"
    git clone --depth 1 --branch "$REF" "$CLONE_URL" "$DEST"
  else
    command -v tar >/dev/null 2>&1 || fail "tar is required when Git is not installed."
    ARCHIVE_REPO="${REPO%.git}"
    if command -v curl >/dev/null 2>&1; then
      curl -fL --retry 3 "$ARCHIVE_REPO/archive/refs/heads/$REF.tar.gz" -o "$TMP/rover.tar.gz"
    elif command -v wget >/dev/null 2>&1; then
      wget -q --tries=3 "$ARCHIVE_REPO/archive/refs/heads/$REF.tar.gz" -O "$TMP/rover.tar.gz"
    else
      fail "curl or wget is required to download ROVER."
    fi
    tar -xzf "$TMP/rover.tar.gz" -C "$TMP"
    EXTRACTED="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d -name 'rover-agent-free-*' | head -n 1)"
    [ -n "$EXTRACTED" ] || fail "Could not locate the extracted ROVER repository."
    mv "$EXTRACTED" "$DEST"
  fi
fi

cd "$DEST"
say "Starting canonical full installation"
if [ -x ./setup.sh ]; then
  exec ./setup.sh "$@"
fi
# A checkout that lost the executable bit is run through bash rather than
# chmodded: chmod leaves the file modified, and the next update would refuse the
# checkout as a local change the person never made. The repository commits
# setup.sh 100755, so a normal clone takes the branch above.
exec bash ./setup.sh "$@"
