#!/usr/bin/env bash
# Put an image that is already in the registry on a site, and go back to the previous one when
# the site does not answer afterwards.
#
#   release/promote.sh <version tag or commit>
#
# Run it from a checkout of the site's repository, with its history: the ref is resolved there.
# Nothing is built here. The image is the one the build-image.yml workflow tested and published
# as <IMAGE_REPOSITORY>:sha-<commit> when that commit was the head of a push. A release and a
# rollback are this same script: a rollback names an older commit and sets
# RUN_MIGRATIONS=false and UPDATE_CHECKOUT=false.
#
#   0. Check the page settings (check_site.py --arguments-only). If they are not valid, stop.
#   1. Resolve the ref to a commit, then read two digests from the registry: the commit's image
#      and the image the tag <POINTER_TAG> points at now. Then open a session on the host. If
#      any of the three fails, stop: nothing was changed.
#   2. Point <IMAGE_REPOSITORY>:<POINTER_TAG>, the tag the host pulls, at the commit's image.
#   3. remote.sh on the host: update the checkout that holds the compose file, pull, check that
#      the tag brought that image, migrations, restart, check that the container runs that image.
#   4. check_site.py from here: the pages a visitor opens, as the settings name them.
#
# When 2, 3 or 4 fails, the same three steps run with the previous image, without migrations and
# without updating the checkout: the way back needs the registry and the host, never git.
#
# Exit codes:
#   0  released.
#   1  not released, and the site is on the image it had: the host was not changed, or it
#      was put back and its pages answer.
#   2  not released, and nobody saw the site working: going back failed too, or the host was
#      changed and the image was already the one in place, so there was nothing to go
#      back to.
#
# What this script does not see or undo:
#   - A run that is cancelled or runs out of time stops where it is and puts nothing back. Its
#     log says how far it got. <POINTER_TAG> may then name an image the host never started, and
#     the next run would take it as the previous image: go back first, naming the last good
#     commit.
#   - The previous image is the one <POINTER_TAG> names when the run starts. The container is
#     not asked.
#   - The host step has no time limit of its own. If it hangs, the job's limit ends the run.
#   - A migration that fails without an error code (see remote.sh) is not seen.
#
# It needs git, python3, gcloud (authenticated) and docker with buildx (logged in to the
# registry).
#
# Settings, from the environment:
#   IMAGE_REPOSITORY  registry path of the image, without a tag            required
#   VM_NAME           host that runs the site                              required
#   VM_ZONE           its zone                                             required
#   GCP_PROJECT       project of the host and of the registry              required
#   VM_PATH           folder of the compose file on the host               required
#   SITE_URL          public address of the site                           required
#   POINTER_TAG       tag the host pulls                                   production
#   COMPOSE_FILE      compose file, inside VM_PATH                         docker-compose.<POINTER_TAG>.yml
#   SERVICE           compose service of the app                           app
#   RUN_MIGRATIONS    true or false                                        true
#   UPDATE_CHECKOUT   update the host's checkout first, true or false      true
#   MIGRATE_CMD       migration command, run in the service                python nori.py migrate:upgrade
#   RUN_AS            user of the host that owns Docker and the checkout   sembei
#   SITE_WAIT         seconds to wait for the health path                  90
#   HEALTH_PATH       path that answers 200 when the app is up             /health
#   SITE_PAGES        paths that must answer 200, separated by spaces      (empty)
#   SITE_LISTINGS     the same, and each must link to a sampled page       (empty)
#   SITE_SAMPLE_PREFIX  sample the pages the sitemap lists under it        (empty: no sitemap)
#   SITE_SAMPLES      how many pages of the sitemap to request             3
#   PROMOTE_REASON    why, for the summary of a rollback                   (empty)
# With no SITE_PAGES and no SITE_LISTINGS, the home page is the one page. SITE_LISTINGS needs
# SITE_SAMPLE_PREFIX. See check_site.py.
set -euo pipefail

ref="${1:?usage: promote.sh <version tag or commit>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

: "${IMAGE_REPOSITORY:?set IMAGE_REPOSITORY}" "${VM_NAME:?set VM_NAME}" "${VM_ZONE:?set VM_ZONE}"
: "${GCP_PROJECT:?set GCP_PROJECT}" "${VM_PATH:?set VM_PATH}" "${SITE_URL:?set SITE_URL}"
POINTER_TAG="${POINTER_TAG:-production}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.$POINTER_TAG.yml}"
SERVICE="${SERVICE:-app}"
RUN_MIGRATIONS="${RUN_MIGRATIONS:-true}"
UPDATE_CHECKOUT="${UPDATE_CHECKOUT:-true}"
MIGRATE_CMD="${MIGRATE_CMD:-python nori.py migrate:upgrade}"
SITE_WAIT="${SITE_WAIT:-90}"
RUN_AS="${RUN_AS:-sembei}"

# The arguments of the page check. A setting that is not given is not passed, so check_site.py
# applies its own default. read -a splits on spaces and newlines without expanding `*` or `?`.
checks=(--base-url "$SITE_URL" --wait "$SITE_WAIT")
[ -z "${HEALTH_PATH:-}" ] || checks+=(--health-path "$HEALTH_PATH")
read -r -d '' -a pages <<< "${SITE_PAGES:-}" || true
for path in "${pages[@]}"; do checks+=(--page "$path"); done
read -r -d '' -a listings <<< "${SITE_LISTINGS:-}" || true
for path in "${listings[@]}"; do checks+=(--listing "$path"); done
[ -z "${SITE_SAMPLE_PREFIX:-}" ] || checks+=(--sample-prefix "$SITE_SAMPLE_PREFIX")
[ -z "${SITE_SAMPLES:-}" ] || checks+=(--samples "$SITE_SAMPLES")

report() {
  # The outcome, on the log and in the run's summary when there is one.
  printf '%s\n' "$@"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    {
      printf '%s\n\n' "$@"
      if [ -n "${PROMOTE_REASON:-}" ]; then printf 'Reason: %s\n\n' "$PROMOTE_REASON"; fi
    } >> "$GITHUB_STEP_SUMMARY"
  fi
}

stop() {
  report "FAIL $*"
  exit 1
}

digest_of() {
  # The digest <IMAGE_REPOSITORY>:<tag> points at. It fails when the registry has no such tag
  # or does not answer; gcloud's own message says which.
  local digest
  digest="$(gcloud artifacts docker images describe "$IMAGE_REPOSITORY:$1" \
    --project "$GCP_PROJECT" --format 'value(image_summary.digest)')" || return 1
  [[ "$digest" == sha256:* ]] || return 1
  printf '%s\n' "$digest"
}

point_at() {
  # Copies the manifest inside the registry: nothing is pulled or built. The copy may wrap a
  # single manifest in an index, so the tag's digest can differ from the one given here. That
  # is why remote.sh compares layers and not digests.
  docker buildx imagetools create --tag "$IMAGE_REPOSITORY:$POINTER_TAG" "$IMAGE_REPOSITORY@$1"
}

host_session() {
  gcloud compute ssh "$VM_NAME" --zone "$VM_ZONE" --project "$GCP_PROJECT" --tunnel-through-iap --command "$1"
}

on_host() {
  # remote.sh runs on the host with its settings written above it, quoted for bash.
  local digest="$1" migrations="$2" checkout="$3"
  {
    printf 'IMAGE_REPOSITORY=%q\n' "$IMAGE_REPOSITORY"
    printf 'POINTER_TAG=%q\n' "$POINTER_TAG"
    printf 'EXPECT_DIGEST=%q\n' "$digest"
    printf 'VM_PATH=%q\n' "$VM_PATH"
    printf 'COMPOSE_FILE=%q\n' "$COMPOSE_FILE"
    printf 'SERVICE=%q\n' "$SERVICE"
    printf 'RUN_MIGRATIONS=%q\n' "$migrations"
    printf 'UPDATE_CHECKOUT=%q\n' "$checkout"
    printf 'MIGRATE_CMD=%q\n' "$MIGRATE_CMD"
    printf 'RUN_AS=%q\n' "$RUN_AS"
    cat "$here/remote.sh"
  } | host_session 'bash -s'
}

step=''

put_in_production() {
  # One attempt with one image. Each step is tested by hand: inside an `if`, bash does not stop
  # a function at its first failed command. After a failure, $step names the step that failed.
  local digest="$1" migrations="$2" checkout="$3"
  step='registry tag'
  echo "--- registry: $POINTER_TAG -> $digest ---"
  point_at "$digest" || return 1
  step='host'
  echo "--- host: $VM_NAME ---"
  on_host "$digest" "$migrations" "$checkout" || return 1
  step='pages'
  echo "--- pages: $SITE_URL ---"
  python3 "$here/check_site.py" "${checks[@]}" || return 1
}

# A page setting that is wrong would fail the page check only after the site has changed, and
# again after going back.
python3 "$here/check_site.py" "${checks[@]}" --arguments-only ||
  stop "the page check settings are not valid: check SITE_URL, SITE_WAIT, SITE_PAGES, SITE_LISTINGS," \
    "SITE_SAMPLE_PREFIX, SITE_SAMPLES and HEALTH_PATH. Nothing was changed."

commit="$(git rev-parse --verify --quiet --end-of-options "${ref}^{commit}")" ||
  stop "'$ref' is not a tag or commit of this repository. Nothing was changed."
name="$ref ($commit)"

target="$(digest_of "sha-$commit")" ||
  stop "the registry has no image for commit $commit ($IMAGE_REPOSITORY:sha-$commit)." \
    "An image is published only for a commit that was the head of a push to the build branch" \
    "and passed its test. Nothing was changed."
previous="$(digest_of "$POINTER_TAG")" ||
  stop "could not read which image $IMAGE_REPOSITORY:$POINTER_TAG points at, so there would be" \
    "nothing to go back to. Nothing was changed."

# The first session also creates this runner's SSH key, so the key is never made while the
# host script is waiting on stdin.
host_session true < /dev/null ||
  stop "could not open a session on $VM_NAME. Nothing was changed."

echo "release:  $name"
echo "image:    $target"
echo "previous: $previous"

if put_in_production "$target" "$RUN_MIGRATIONS" "$UPDATE_CHECKOUT"; then
  report "RELEASED $name: $POINTER_TAG runs $target (before: $previous)."
  exit 0
fi

failed="FAILED $name at the $step step"
echo "FAIL $name did not hold."
if [ "$previous" = "$target" ]; then
  if [ "$step" = 'registry tag' ]; then
    report "$failed: that image was already the one in $POINTER_TAG and the host was not touched."
    exit 1
  fi
  report "$failed: that image was already the one in $POINTER_TAG, so there is nothing to go back to." \
    "The site needs attention now."
  exit 2
fi

undone=''
if [ "$RUN_MIGRATIONS" = true ]; then
  undone=' Migrations are not undone: if the release applied one, the previous image runs on the new schema.'
fi

echo "--- going back to $previous ---"
if put_in_production "$previous" false false; then
  report "$failed: $POINTER_TAG is back on the previous image $previous and its pages answer.$undone"
  exit 1
fi

report "$failed, and going back to $previous failed too, at the $step step. The site needs attention now.$undone"
exit 2
