# Repository policy

[`repo-policy.yaml`](repo-policy.yaml) is the organisation's repository
policy: what every repository must meet, depending on its lifecycle status
and on what it builds, written so that a program can check it. It is the
single place for these rules: settings, rulesets, environments, workflows,
community files, labels, Dependabot, citation metadata and release
publishing. Prose elsewhere (READMEs, guides) explains them and points
here; it can't add or except anything.

The checks are read-only and run by the repo-policy engine, which lives in
[uniqueg/lloping-llama](https://github.com/uniqueg/lloping-llama) (`policy/`,
documented in its `docs/policy.md`), together with the JSON Schema of the
format:

- the [`check-policy`](../actions/check-policy/README.md) action, in the
  `prepare` job of release workflows (release-blocking items) and on pull
  requests (the items whose files a pull request changes);
- the organisation's sweep, on a schedule, which also reads the items only
  an admin can see (planned);
- this repository's CI (job `policy`), which validates the spec and shows
  what a change requires (see [Changing the policy](#changing-the-policy)).

## Format

The spec has four parts:

- `lifecycle`: the statuses `prototype`, `testbed` and `production`, which
  are cumulative: an item for `testbed` also applies to `production`, so a
  promotion only adds items. The engine adds `dormant` (only security
  items, plus a check for new activity) and `archived` (only GitHub's
  archived flag).
- `kinds`: what a repository builds (`python`, `pypi`, `npm`, `image`,
  `helm-chart`, `actions`, `release-assets`), independent of its status.
  Items for kinds apply to repositories with any of them.
- `repos`: each repository's status and kinds, with its exceptions and
  confirmations. Archived repositories need no entry. A repository that
  isn't archived and has no entry is reported as `lifecycle.classify`
  until it gets one.
- `items`: the requirements. Each has a stable ID (used in reports and
  issues), a title, the minimum status and the kinds it applies to, a
  typed check, the least credential that can check it (`tier`: `files`,
  `public` or `admin`), how to fix a gap (`fix`), whether it blocks a
  release (`release_blocking`), and whether its details may appear in
  public (`visibility`). `paths` lists the files an item covers, for the
  checks on pull requests.

[`reference/rulesets/`](reference/rulesets/) holds the rules each ruleset
must have, compared with a repository's ruleset as a subset: every rule and
setting listed must be there, others may be added. Branch rulesets name
their branch; tag rulesets name no tags, as some repositories release
under other tag prefixes (e.g., `chart-v`). `bypass/` holds the bypass
lists, which only an admin can read.

The spec is public, like this repository: it holds names only (logins,
secret and variable names), never values. Items whose details shouldn't
appear in public logs or issues (environments, secrets, security settings)
are `private`: public outputs count them without names.

## Exceptions and confirmations

An exception sits on the repository's entry, with the item, the reason,
the expiry date and, for a release-blocking item, the decision (an ID or a
link) that allows it:

```yaml
repos:
  my-repo:
    status: production
    kinds: [python]
    exceptions:
      - item: branching.model
        reason: Extra deployment branches until the migration
        decision: <decision ID or link>
        expires: 2027-03-31
```

An exception lasts at most 6 months; once it has expired, the item counts
as a gap again. Renew it with a new pull request, or fix the gap.

Items of type `confirmed` cover facts that no API shows, such as a package
registry's trusted publisher. A maintainer checks them and records a
confirmation on the repository's entry, which is asked again when it
expires:

```yaml
    confirmations:
      - item: publish.pypi
        by: <GitHub login>
        date: 2026-12-10
        evidence: PyPI project settings, publisher release.yml / environment release
        expires: 2027-06-10
```

## Changing the policy

Change the spec by pull request, like the labels. On a pull request, the
`policy` job of CI validates the spec and lists, per repository, the items
that the change makes required or no longer required, and how many of them
are gaps now (public items only). A promotion to `production` thus shows
what it costs before it is merged.

The spec is read from `main` when the checks run, so a merged change
reaches every repository at once, also their release gates. If a change
would block a pending release, add an exception in the same pull request.

Repositories pin a release of `check-policy`, and with it the engine of
that release (`engine-ref`), so the spec on `main` must stay readable by
the engines of the releases still in use: a change that uses a feature of
a newer engine (a new check type or field) waits until the repositories
have moved to a release with that engine. CI validates the spec with the
engine of the current `engine-ref` only.

Run the checks locally (Python 3.12 or later; `gh` logged in for anything
beyond `validate` and checks of a clone at tier `files`):

```sh
# The commit of `engine-ref` in actions/check-policy/action.yml
ref=<commit SHA>
url=https://github.com/uniqueg/lloping-llama
pip install "repo-policy @ git+${url}@${ref}#subdirectory=policy"
repo-policy validate --spec policy/repo-policy.yaml
repo-policy status-diff --spec policy/repo-policy.yaml --base origin/main
# One repository, from a clone of it, without API calls
repo-policy check --spec policy/repo-policy.yaml --repo <repo> \
  --clone <path of the clone> --tier files
```
