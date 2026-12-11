# Check policy

Checks a repository against the organisation's [repository
policy](../../policy/README.md) (`policy/repo-policy.yaml`), read-only, with
the repo-policy engine of
[uniqueg/lloping-llama](https://github.com/uniqueg/lloping-llama), which the
action installs pinned to a commit (`engine-ref`). It fails on:

- **gaps:** items that apply to the repository (by its lifecycle status and
  kinds in the spec) and aren't met, exceptions that have expired, and
  results with a status the action doesn't know;
- **items not checked** for any reason but the run's tier, e.g., a failed
  API call: an unchecked item never passes;
- an invalid spec or invalid inputs.

Items that need a higher tier than the run has (e.g., `admin` items in a
run with `GITHUB_TOKEN`) don't fail: a notice lists them, as they are left
to the organisation's sweep, which reads them with an admin-level
credential (planned; until it runs, they are checked by hand). A
repository that the spec doesn't list fails with `lifecycle.classify`
until it gets an entry.

Each failing public item is an error annotation with the item ID, its
title and what is wrong; exceptions are notices, and exceptions and
confirmations that expire within 30 days are warnings. The step summary
has a table of the public items. Private items (environments, secrets,
security settings) are only counted, never named, because the logs of
public repositories are public; their details will be in the sweep's
private report. The outputs `failed` and `failed-private` list the failing
public items and count the private ones.

## Usage

Pin the commit and version of a
[release](https://github.com/elixir-cloud-aai/.github/releases) of this
repository; Dependabot (`github-actions` ecosystem) in the calling
repository bumps the pin to new releases (see
[RELEASING.md](../../RELEASING.md)). The spec is read from `main` of this
repository at run time, so policy changes reach every repository without a
new pin, as long as the engine of each pinned release can read the spec
(see [Changing the policy](../../policy/README.md#changing-the-policy)).
The action runs on GitHub-hosted Linux runners: it sets up Python 3.13 for
the engine with `actions/setup-python`, without changing the job's
`python3` (which runs the action's script and needs 3.10 or later), and
needs `git` and `gh`. The engine's dependencies are installed by hash from
[`engine.lock`](engine.lock).

### Release gate

In the `prepare` job of the release workflow, before anything is built,
check the release-blocking items at the tagged commit. The checkout makes
the file checks read the tagged commit instead of the default branch; the
engine only reads its files, it runs nothing of it. Secrets and variables
can't be listed with `GITHUB_TOKEN`, so check the presence of those the
release uses by expression, which sees exactly what the release will see
(e.g., the Docker Hub credentials of image releases):

```yaml
jobs:
  prepare:
    name: Prepare release
    runs-on: ubuntu-latest
    permissions:
      contents: read
      # check-policy: read the repository's environments
      actions: read
    steps:
      - name: Check out repository
        uses: actions/checkout@<commit SHA> # vX.Y.Z
        with:
          persist-credentials: false
      - name: Check repository policy
        uses: elixir-cloud-aai/.github/actions/check-policy@<commit SHA> # vX.Y.Z
        with:
          clone: .
      - name: Check release credentials
        env:
          HAS_LOGIN: ${{ secrets.DOCKERHUB_LOGIN != '' }}
          HAS_TOKEN: ${{ secrets.DOCKERHUB_TOKEN != '' }}
          HAS_ORG: ${{ vars.DOCKERHUB_ORG != '' }}
        run: |
          if [[ "${HAS_LOGIN}${HAS_TOKEN}${HAS_ORG}" != truetruetrue ]]; then
            echo "::error::Docker Hub secrets or variable missing"
            exit 1
          fi
```

### Pull requests

In `ci.yml`, check the items whose files a pull request changes (e.g., a
workflow, `CITATION.cff` or the Dependabot configuration), from the
checkout alone (tier `files`, no API calls), and let the gate job need the
job:

```yaml
  policy:
    name: Policy
    runs-on: ubuntu-latest
    timeout-minutes: 10
    if: github.event_name == 'pull_request'
    permissions:
      contents: read
    steps:
      - name: Check out repository
        uses: actions/checkout@<commit SHA> # vX.Y.Z
        with:
          persist-credentials: false
          # The base of the pull request, to find the changed files
          fetch-depth: 0
      - name: Check repository policy
        uses: elixir-cloud-aai/.github/actions/check-policy@<commit SHA> # vX.Y.Z
        with:
          gate: align
          tier: files
          clone: .
          paths-from: ${{ github.event.pull_request.base.sha }}
```

The job runs only on pull requests, so the gate allows its skip on pushes
(`allow-skipped: ${{ github.event_name != 'pull_request' && 'policy' || '' }}`,
see [gate](../gate/README.md)).

## Inputs

- `repo`: the name of the repository to check, without owner; default is
  the repository of the workflow run.
- `gate`: `release` (default) checks the release-blocking items only;
  `align` every item that applies; `all` also lists the items that don't
  apply.
- `tier`: the highest credential the run has: `files` (the checkout only,
  no API calls; needs `clone`), `public` (default; the job's
  `GITHUB_TOKEN`) or `admin`.
- `spec`: the spec, as a file path or `gh:<owner>/<repo>/<path>@<ref>`;
  default is `gh:elixir-cloud-aai/.github/policy/repo-policy.yaml@main`.
- `clone`: the path of a checkout of the repository; the file checks then
  read the files git tracks there instead of the default branch through
  the API. Default is none.
- `paths-from`: a base ref or commit SHA; only the items whose `paths`
  match a file that the checkout's `HEAD` changed against it are checked.
  Needs `clone`, with the base's history (`fetch-depth: 0`). Default is
  every item.
- `engine-ref`: the commit SHA of uniqueg/lloping-llama whose engine is
  installed. Dependabot doesn't bump it, nor [`engine.lock`](engine.lock):
  both move together, by pull request, once the new engine passed this
  repository's CI (see [RELEASING.md](../../RELEASING.md)).
- `token`: the token for the GitHub API; default is the job's
  `GITHUB_TOKEN`, which needs `contents: read`, `actions: read` for
  `environments.release` at tier `public` or higher, and `issues: read`
  for `issues.labelled` at gate `align`.

## Outputs

- `engine`: the path of the installed `repo-policy` executable, for
  further commands in later steps of the job (e.g., `repo-policy validate`).
- `failed`: the IDs of the public items that failed, separated by spaces;
  empty if none. Both `failed` and `failed-private` are set only when the
  engine produced results (not for invalid inputs or an engine error), so
  read them together with the step's outcome.
- `failed-private`: the number of private items that failed.

## Tests

The action's script, [`check.py`](check.py), uses the Python standard
library only. CI tests it on two levels:

- the script's unit tests in
  [`tests/check-policy/`](../../tests/check-policy/) (`unittest`, against a
  stand-in for the engine): the engine's command line, which results fail
  the check (also unknown statuses, and an exit status the results don't
  explain), the notices for higher tiers, exceptions and expiring entries,
  the outputs, and that private items never reach annotations, outputs or
  the summary;
- the action itself, in the `policy` job: on this repository's files with
  the spec of the commit (passes), and on a spec with a gap
  ([`tests/check-policy/fixtures/gap.yaml`](../../tests/check-policy/fixtures/gap.yaml);
  fails on exactly that gap).
