# sembeimx/.github

Centralized GitHub configuration for the **Sembei** organization. This repository holds:

- `profile/README.md` — public organization profile shown at [github.com/sembeimx](https://github.com/sembeimx)
- `.github/workflows/*.yml` — **reusable workflows** consumed by other Sembei repositories

---

## Reusable Workflows

### `deploy.yml` — Deploy to Sembei Platform

Builds a Docker image, pushes to Artifact Registry, and deploys to a Sembei VM (staging or production) via IAP SSH.

**Architecture it assumes**:

```
GitHub Actions ──── Workload Identity Federation ───▶ Service Account (per project + env)
                                                              │
                                                              ├─▶ Artifact Registry (push image)
                                                              │
                                                              └─▶ IAP SSH ─▶ VM ─▶ docker compose pull + migrate + up
```

**Security**:
- No long-lived service account keys — authentication via WIF (OIDC)
- Each call MUST declare `environment:` — WIF binding scopes by `(repository, environment)` pair, so a workflow without an environment cannot authenticate
- WIF provider restricted to `repository_owner == 'sembeimx'`
- Per-VM IAP tunnel access and OS Login privileges

**Usage example** — staging deploy on push to main:

```yaml
# .github/workflows/deploy-staging.yml in your project repo
name: Deploy staging
on:
  push:
    branches: [main]

jobs:
  deploy:
    uses: sembeimx/.github/.github/workflows/deploy.yml@main
    with:
      project_name: hda
      environment: staging
      vm_name: sembei-staging-vm
      vm_path: /opt/hablemosdeazucar/app
      image_repository: us-central1-docker.pkg.dev/sembei-websites/nori/hda
      service_account: github-hda-staging-deploy@sembei-websites.iam.gserviceaccount.com
      workload_identity_provider: projects/450896011520/locations/global/workloadIdentityPools/github-actions/providers/github
      health_check_host: hda-staging.sembei.mx
```

**Usage example** — production deploy on tag `v*`:

```yaml
# .github/workflows/deploy-production.yml
name: Deploy production
on:
  push:
    tags: ['v*']

jobs:
  deploy:
    uses: sembeimx/.github/.github/workflows/deploy.yml@main
    with:
      project_name: hda
      environment: production
      vm_name: sembei-vm
      vm_path: /opt/hablemosdeazucar/app
      image_repository: us-central1-docker.pkg.dev/sembei-websites/nori/hda
      service_account: github-hda-prod-deploy@sembei-websites.iam.gserviceaccount.com
      workload_identity_provider: projects/450896011520/locations/global/workloadIdentityPools/github-actions/providers/github
      health_check_host: hablemosdeazucar.com
```

**Per-project prerequisites** (one-time setup):

1. Two GCP Service Accounts created: `github-<project>-staging-deploy` and `github-<project>-prod-deploy`
2. SAs granted `artifactregistry.writer` on the `nori` Artifact Registry repository
3. SAs granted `iap.tunnelResourceAccessor` (project-level with IAM Condition scoping to the specific VM) and `compute.osLogin` on the target VM
4. WIF bindings: `principalSet://.../attribute.repo_env/sembeimx/<repo>:staging` and `:production`
5. Compose files committed to the project repo: `docker-compose.staging.yml` and `docker-compose.production.yml`
6. `.env.staging` and `.env.production` materialized on the VM under the project's `vm_path`

---

## Build once, promote

Two workflows that separate building from releasing. `build-image.yml` builds the image once, tests it and publishes it as `<image_repository>:sha-<commit>`. `promote.yml` puts that image on a site, checks real pages from outside and, when they fail, goes back to the previous image. A release and a rollback are the same step, and neither builds anything.

```
push to main ──▶ build-image.yml: build ─▶ test ─▶ publish sha-<commit>
version tag  ──▶ promote.yml: point the tag ─▶ pull + migrate + restart ─▶ check pages
rollback     ──▶ promote.yml with an older ref, no migrations, no checkout update
```

Before anything changes, `promote.yml` checks the page settings: the address has a scheme, every path starts with `/`, listings have a sample prefix and the sample count is at least 1.

### The three caller files

A site needs a test script (`tests/smoke/run.sh` by default, run with the image name as its only argument) and these files. Both workflows need `contents: read` and `id-token: write` granted by the caller.

**1. Build on `main`**

```yaml
# .github/workflows/build-image.yml
name: Build image
on:
  push:
    branches: [main]

jobs:
  image:
    permissions:
      contents: read
      id-token: write
    uses: sembeimx/.github/.github/workflows/build-image.yml@main
    with:
      image_repository: <region>-docker.pkg.dev/<gcp-project>/<repository>/<project>
      environment: staging
      service_account: <staging service account email>
      workload_identity_provider: <provider resource path>
      mysql_image: mysql:8.0   # leave out when the test needs no database
```

**2. Release on a version tag**

```yaml
# .github/workflows/deploy-production.yml
name: Deploy production
on:
  push:
    tags: ['v*']

jobs:
  release:
    permissions:
      contents: read
      id-token: write
    uses: sembeimx/.github/.github/workflows/promote.yml@main
    with:
      ref: ${{ github.ref_name }}
      project_name: <project>
      image_repository: <region>-docker.pkg.dev/<gcp-project>/<repository>/<project>
      service_account: <production service account email>
      workload_identity_provider: <provider resource path>
      vm_name: <vm name>
      vm_path: <folder of the compose file on the host>
      site_url: https://example.com
      listings: / /blog
      sample_prefix: /blog/post/
```

**3. Roll back by hand**

```yaml
# .github/workflows/rollback-production.yml
name: Rollback production
on:
  workflow_dispatch:
    inputs:
      ref:
        description: Version tag or commit to go back to
        required: true
        type: string
      reason:
        description: Why (kept in the summary of the run)
        required: true
        type: string

jobs:
  rollback:
    if: github.ref == 'refs/heads/main'
    permissions:
      contents: read
      id-token: write
    uses: sembeimx/.github/.github/workflows/promote.yml@main
    with:
      ref: ${{ inputs.ref }}
      run_migrations: false
      update_checkout: false
      reason: ${{ inputs.reason }}
      project_name: <project>
      image_repository: <region>-docker.pkg.dev/<gcp-project>/<repository>/<project>
      service_account: <production service account email>
      workload_identity_provider: <provider resource path>
      vm_name: <vm name>
      vm_path: <folder of the compose file on the host>
      site_url: https://example.com
      listings: / /blog
      sample_prefix: /blog/post/
```

The host pulls the tag named by `pointer_tag` (by default the environment's name), so its compose file must name the image by that tag.

### Inputs of `build-image.yml`

| Input | Default | What it is |
|---|---|---|
| `image_repository` | required | Registry path without a tag |
| `environment` | required | GitHub environment of the job |
| `service_account` | required | Service account to impersonate |
| `workload_identity_provider` | required | Provider resource path |
| `branch` | `main` | The only branch that gets images |
| `context` | `.` | Docker build context |
| `test_command` | `tests/smoke/run.sh` | Test script, given the image name |
| `mysql_image` | empty | Empty starts no database |
| `mysql_database`, `mysql_user`, `mysql_password` | throwaway values | Passed to the test as `SMOKE_DB_NAME`, `SMOKE_DB_USER`, `SMOKE_DB_PASSWORD`, with `SMOKE_DB_HOST` and `SMOKE_DB_PORT` |
| `timeout_minutes` | `20` | Time limit of the job |

### Inputs of `promote.yml`

| Input | Default | What it is |
|---|---|---|
| `ref` | required | Version tag or commit |
| `project_name` | required | Used for the concurrency group, shared with `deploy.yml` |
| `image_repository`, `service_account`, `workload_identity_provider` | required | As above |
| `vm_name`, `vm_path`, `site_url` | required | Host, folder of the compose file, public address |
| `environment` | `production` | GitHub environment of the job |
| `pointer_tag` | the environment | Tag the host pulls |
| `gcp_project`, `vm_zone` | as in `deploy.yml` | Project and zone |
| `run_migrations`, `update_checkout` | `true` | Both `false` for a rollback |
| `migrate_command` | as in `deploy.yml` | Run in the service before the restart |
| `reason` | empty | Kept in the summary of the run |
| `health_path` | `/health` | Starts with `/`. Waited for before the pages |
| `pages` | empty | Paths that must answer 200, each starting with `/`, separated by spaces |
| `listings` | empty | Paths, each starting with `/`, that must also link to a page under `sample_prefix` (which they need) |
| `sample_prefix` | empty | Starts with `/`. Sample pages of the sitemap (`/sitemap.xml`) under it; each must show a heading |
| `samples` | `3` | How many pages to sample, at least 1 |
| `compose_file` | `docker-compose.<pointer_tag>.yml` | Inside `vm_path` |
| `service` | `app` | Compose service of the app |
| `run_as` | `sembei` | User of the host that owns Docker and the checkout |
| `timeout_minutes` | `20` | Time limit of the job |

With no `pages` and no `listings`, the home page is the one page checked.

### Exit codes of a release

| Code | Meaning |
|---|---|
| `0` | Released |
| `1` | Not released. The site is on the image it had |
| `2` | Not released, and nobody saw the site working. It needs attention now |

### What a release does not see or put back

- **Migrations are not undone.** After a failed release or a rollback, the older image runs on the newer schema.
- **A migration command that fails with exit code 0 is not seen.** Check the tables in the test script.
- **A cancelled or timed out run puts nothing back.** Go back first, naming the last good commit.
- **The previous image is the one the pointer tag names**, not the one the container runs.
- **The checkout on the host stays updated** when a release goes back, compose file included.
- **Only the listed pages are checked.** A fault elsewhere on the site passes.
- **A published `sha-<commit>` is never replaced.** `deploy.yml` also pushes that tag, without testing, so do not let both build the same commit into the same `image_repository`.

---

## Contributing

Changes to reusable workflows here affect ALL Sembei projects that reference them. Test changes by:

1. Pointing one project's `uses: sembeimx/.github/.github/workflows/deploy.yml@<your-branch>` to a feature branch
2. Trigger a deploy
3. Verify behavior
4. Merge to `main` once validated
