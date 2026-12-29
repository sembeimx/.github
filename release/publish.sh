#!/usr/bin/env bash
# Publish a local image as <IMAGE_REPOSITORY>:sha-<commit>, once.
#
#   release/publish.sh <local image> <commit>
#
# The build-image.yml workflow runs this after the image has passed the caller's test. If the
# registry already has an image for the commit, that one stays: a release must get the image
# that was tested and published first, not a later build of the same commit. If the registry
# cannot be read, nothing is pushed.
#
# It needs gcloud (authenticated) and docker (logged in to the registry).
set -euo pipefail

image="${1:?usage: publish.sh <local image> <commit>}"
commit="${2:?usage: publish.sh <local image> <commit>}"
: "${IMAGE_REPOSITORY:?set IMAGE_REPOSITORY}"
tag="sha-$commit"

# The listing succeeds with or without the tag and fails only when the registry cannot be
# read. `gcloud artifacts docker images describe` fails in both cases, so it cannot tell a new
# commit from a registry that did not answer.
tags="$(gcloud artifacts docker tags list "$IMAGE_REPOSITORY" --format 'value(tag.basename())')" || {
  echo "FAIL could not read the tags of $IMAGE_REPOSITORY. Nothing was pushed."
  exit 1
}
if grep -qxF -- "$tag" <<< "$tags"; then
  echo "$IMAGE_REPOSITORY:$tag is already published. It is not replaced."
  exit 0
fi

docker tag "$image" "$IMAGE_REPOSITORY:$tag"
docker push "$IMAGE_REPOSITORY:$tag"
echo "PUBLISHED $IMAGE_REPOSITORY:$tag"
