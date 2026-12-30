#!/usr/bin/env bash
# The host's half of a release. promote.sh sends this file over SSH with its settings written
# above it: IMAGE_REPOSITORY, POINTER_TAG, EXPECT_DIGEST, VM_PATH, COMPOSE_FILE, SERVICE,
# RUN_MIGRATIONS, UPDATE_CHECKOUT, MIGRATE_CMD and RUN_AS.
#
# The compose file names the image by the tag <POINTER_TAG>, so `docker compose pull` brings
# whatever that tag points at. The release is named by a digest. Before anything changes, and
# again after the restart, this script checks that both are the same image by comparing their
# layers. Digests are not compared: the tag may point at an index that wraps the image.
#
# The file arrives on stdin (`bash -s`), so the steps live in a function that runs with stdin
# closed. A command that reads stdin, as `docker compose run` does, would otherwise take the
# rest of this file, and bash would end early with exit code 0: migrated, never restarted.
#
# Docker and the checkout belong to the user <RUN_AS>; the SSH user reaches them with sudo.
set -euo pipefail

as_owner=(sudo -u "$RUN_AS")
compose=("${as_owner[@]}" docker compose -f "$COMPOSE_FILE")
release="$IMAGE_REPOSITORY@$EXPECT_DIGEST"

layers() {
  "${as_owner[@]}" docker image inspect "$1" --format '{{json .RootFS.Layers}}'
}

main() {
  local wanted container running

  cd "$VM_PATH"

  # Only a release updates the checkout that holds the compose file. Going back leaves it as
  # it is: the way back must work when git does not answer or the checkout has diverged.
  if [ "$UPDATE_CHECKOUT" = true ]; then
    echo '--- compose file ---'
    "${as_owner[@]}" git pull --ff-only
  fi

  echo '--- pull ---'
  "${compose[@]}" pull
  "${as_owner[@]}" docker pull --quiet "$release"
  wanted="$(layers "$release")"
  if [ -z "$wanted" ] || [ "$(layers "$IMAGE_REPOSITORY:$POINTER_TAG")" != "$wanted" ]; then
    echo "FAIL $IMAGE_REPOSITORY:$POINTER_TAG did not bring the image of this release ($EXPECT_DIGEST)."
    echo 'The container was not touched.'
    exit 1
  fi

  echo '--- images that no tag names and no container runs ---'
  # Here, and not after the restart: the image this release replaces is still running, so it
  # stays on the host until the next release and going back to it needs no download.
  # Housekeeping: a failure here is reported and stops nothing.
  "${as_owner[@]}" docker image prune -f || echo 'WARN unused images were not removed. The release goes on.'

  if [ "$RUN_MIGRATIONS" = true ]; then
    echo '--- migrations ---'
    # Only the exit code is checked, and a migration command may exit 0 even when a migration
    # failed. The test that build-image.yml runs before publishing the image is where the
    # migrations must be applied on an empty database and their tables checked. A migration that
    # fails only on this database is not seen here: the release goes on to the restart, and only
    # the page checks can still catch it.
    # MIGRATE_CMD is a command with its arguments: it is split on purpose.
    # shellcheck disable=SC2086
    "${compose[@]}" run --rm -T "$SERVICE" $MIGRATE_CMD
  fi

  echo '--- restart ---'
  "${compose[@]}" up -d
  container="$("${compose[@]}" ps -q "$SERVICE")"
  if [ -z "$container" ]; then
    echo "FAIL $SERVICE has no container after the restart."
    exit 1
  fi
  running="$("${as_owner[@]}" docker inspect "$container" --format '{{.Image}}')"
  if [ "$(layers "$running")" != "$wanted" ]; then
    echo "FAIL the container of $SERVICE does not run the image of this release ($EXPECT_DIGEST)."
    exit 1
  fi
  echo "OK $SERVICE runs the image of this release ($EXPECT_DIGEST)."
  "${compose[@]}" ps
}

main < /dev/null
