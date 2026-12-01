# Publish release

Creates the GitHub release of a tag in the organisation's release notes
format, from the release workflow:

1. the **curated notes** of the release, a file in the calling repository
   (e.g., `docs/releases/1.2.0.md`): an intro paragraph saying what the
   release brings, with a link to the upgrade or migration guide if there is
   one, then grouped sections, empty ones left out, in this order:
   `## Breaking changes`, `## Features`, `## Security`, `## Fixes`,
   `## Documentation`, `## Maintenance`; each bullet ends with its issue and
   pull request numbers, e.g., `(#12, #34)`;
2. `## Commits`: GitHub's [generated release notes][generated-notes],
   verbatim (including "New Contributors"), without their
   `## What's Changed` header;
3. last, GitHub's generated `**Full Changelog**: …` line.

With `check-only`, the action only checks that the release can be created
(the curated notes, the settings, the tags and the existing releases; see
[Behaviour](#behaviour)), so that the `prepare` job of the release workflow
fails before anything is published.

## Usage

Pin the commit and version of a
[release](https://github.com/elixir-cloud-aai/.github/releases) of this
repository; Dependabot (`github-actions` ecosystem) in the calling
repository bumps the pin to new releases (see
[RELEASING.md](../../RELEASING.md)). The action runs on GitHub-hosted Linux
runners (it needs Python 3.10 or later as `python3`, and `gh`) and needs a
checkout of the tagged commit for the curated notes:

```yaml
jobs:
  prepare:
    name: Prepare release
    permissions:
      contents: read
    steps:
      - name: Check out repository
        uses: actions/checkout@<commit SHA> # vX.Y.Z
        with:
          persist-credentials: false
      # ... check the tag, set `version` ...
      - name: Check release notes
        uses: elixir-cloud-aai/.github/actions/publish-release@<commit SHA> # vX.Y.Z
        with:
          notes: docs/releases/${{ steps.version.outputs.version }}.md
          check-only: "true"

  # ... build, scan and publish the artefacts ...

  publish:
    name: Publish release
    needs: [prepare, push]
    concurrency:
      group: ${{ github.workflow }}-publish
      cancel-in-progress: false
    permissions:
      contents: write
    steps:
      - name: Check out repository
        uses: actions/checkout@<commit SHA> # vX.Y.Z
        with:
          persist-credentials: false
      - name: Create release
        uses: elixir-cloud-aai/.github/actions/publish-release@<commit SHA> # vX.Y.Z
        with:
          notes: docs/releases/${{ needs.prepare.outputs.version }}.md
          commit: ${{ github.sha }}
          # Optional: files to attach, e.g., a packaged Helm chart
          assets: |
            dist/app-${{ needs.prepare.outputs.version }}.tgz
```

Run `publish` last, after all artefacts are published, so that the release
appears only once everything it announces exists. Give it a concurrency
group per repository (e.g., `group: ${{ github.workflow }}-publish`,
`cancel-in-progress: false`), so that releases of two tags don't both decide
to be the latest release.

## Inputs

- `notes` (required): the path of the curated notes, relative to the
  workspace.
- `tag`: the tag of the release, which must exist on GitHub
  (`gh release create --verify-tag`); default is the tag of the workflow run
  (`github.ref_name`).
- `prerelease`: `auto` (default), `true` or `false`. `auto` makes a
  pre-release of versions below 1.0.0 and of `a`, `b` and `rc` versions
  (e.g., `v0.4.0`, `1.2.0rc1`, `v2.0.0-beta.1`), and fails for tags that are
  no versions.
- `previous-tag`: the tag that GitHub's generated notes start from; it must
  exist and be lower than `tag`. Default is the highest lower version with a
  published release whose tag exists (pre-releases included, drafts not),
  except, for a final release, its own
  pre-releases, so that `## Commits` of `1.2.0` covers everything since
  `1.1.0`, not since `1.2.0rc1`; without one, the highest such version tag
  (e.g., of releases made before the repository published GitHub
  releases); without either, GitHub picks the start.
- `commit`: the commit SHA that the tag must point to, e.g., the one the
  artefacts were built from (`github.sha` or the `prepare` job's output);
  default is no check. Tag rulesets that make release tags immutable make
  this a second line of defence.
- `title`: the title of the release; default is the tag.
- `check-only`: `true` to only check that the release can be created,
  `false` (default) to create it; other values fail.
- `assets`: files to attach to the release, one path per line, relative to
  the workspace (blank lines are skipped); default is none. Each must be a
  regular file, the file names (which become the asset names) must differ
  and use only ASCII letters, digits, `.`, `_` and `-`, not starting or
  ending with `.` (GitHub renames other names), and paths must not contain
  `#` (which `gh` reads as a label). Not checked or used with `check-only`,
  which runs before the files are built.
- `token`: the token for the GitHub API; default is the job's
  `GITHUB_TOKEN`, which needs `contents: write`, or `contents: read` with
  `check-only`.

## Outputs

- `url`: the URL of the created release (empty with `check-only`).

## Behaviour

- **Checks first:** the curated notes must exist and be in the format: an
  intro paragraph (lists and code blocks alone don't count), then only the
  sections above (level 2, each once, in order, none empty), holding bullets
  only, each ending with its numbers; no `## Commits` section and no
  `**Full Changelog**` line, which the action adds; no relative links (also
  in HTML `href` and `src`), which don't resolve on the release page; no
  `TODO` or `FIXME`. Links and marks are checked on every line, also in code
  blocks and comments. An HTML comment on a line of its own counts as a
  blank line (and stays in the release, invisible). Findings are error
  annotations with file and line. Then the settings: the `prerelease`
  policy (`auto` needs a version tag), the tag and `previous-tag` must
  exist, the tag must point to `commit` (if set), and the previous tag must
  be lower than the tag. All of this, and the existing releases below,
  is also checked with `check-only`, before anything is published (but
  drafts are visible only with `contents: write`, so `check-only` with
  `contents: read` doesn't see them).
- **No hard-wrapped lines:** GitHub shows every line break of a release
  body, unlike Markdown files in a repository, so the curated notes go into
  the release with the lines of each paragraph, list item and block quote
  joined (`publish.py unwrap <notes>` prints them so). Wrap the file as
  you like; fenced and indented code, tables, HTML blocks and comments,
  headings, link reference definitions and hard line breaks (two spaces or
  a backslash at the end of a line) stay as they are.
- **No changes to existing releases:** if a draft of the tag exists, the
  action fails before it generates notes: delete the draft (e.g., of a
  failed attempt) and re-run. If a published release of the tag exists,
  `check-only` fails (release the next version); creating it passes without
  changes only if the release's body starts with the curated notes
  (unwrapped, or as written for releases of earlier versions) and it
  has the same title and pre-release flag, and an asset with the name of
  each file of `assets`, with the file's SHA-256 if GitHub reports the
  asset's digest (e.g., when the job is re-run after a creation that
  succeeded but wasn't reported; the generated part may differ by then),
  and fails otherwise. So re-run only the failed jobs: re-running
  `prepare` too fails there, as the release exists. Published releases are
  never changed (with immutable releases, they can't be).
- **Assets:** with `assets`, `gh release create` creates the release as a
  draft, uploads the files, and publishes it only then (with the flags
  above), so that releases are complete when they appear, also with
  [immutable releases][immutable-releases], whose assets can't be added
  after publishing. If an upload or the publishing fails, `gh` deletes the
  draft, so that a re-run of the job starts afresh; if deleting it fails
  too, delete the draft and re-run.
- **Latest release:** a pre-release is never the latest release; a release
  is the latest unless a published release (not a pre-release) has a
  higher version, e.g., for a patch of an older line. For tags that are no
  versions, GitHub decides.
- **Unexpected generated notes** (no final `**Full Changelog**` line) are
  kept as they are, with a warning, so that a change of GitHub's format
  doesn't fail the release after the artefacts are published.
- The body of the release also goes to the job summary.

The action's script, [`publish.py`](publish.py), uses the Python standard
library and `gh` only; its tests are in
[`tests/publish-release/`](../../tests/publish-release/).

[generated-notes]: <https://docs.github.com/en/repositories/releasing-projects-on-github/automatically-generated-release-notes>
[immutable-releases]: <https://docs.github.com/en/code-security/supply-chain-security/understanding-your-software-supply-chain/immutable-releases>
