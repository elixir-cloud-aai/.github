#!/usr/bin/env python3
"""Check, tag and verify the release image of a version, by its digest.

Run by the `release-image` action (see its README) in the job that releases
an image after it was pushed by digest and scanned. The action attests and
signs the digest between the two commands of this script:

`check`: before anything is attested or signed, fail unless the settings
    are well-formed (a fully qualified image name, a `sha256:` digest, a
    release tag) and the version's image tag doesn't exist yet or points to
    the digest already (a re-run of the same release). A published version
    never moves to another digest.
`tag`: check the version's image tag again (another run may have set it
    since `check`), then tag the digest, copied as is (no new index around
    a single manifest), with the version and, if it is the highest stable
    release, with `latest`, then check that each tag points to the digest.

`latest` follows the rule of `publish-release`, whose code it uses (see
`publish_release.is_latest`), so that, from 1.0.0, the image's `latest` and
the GitHub release marked "Latest" are the same release; below 1.0.0, where
`publish-release` makes every release a pre-release, the highest stable
version still gets `latest`. Tags of other prefixes (other packages or
charts of the repository) don't count.

The settings are read from the environment (see `Settings`). Errors are
printed as error annotations to standard error; on success, the outputs are
written to `GITHUB_OUTPUT`. Needs Python 3.10 or later, the GitHub CLI
(`gh`; for `latest: auto` only) and Docker with Buildx (`docker buildx
imagetools`), as on GitHub-hosted Linux runners, and the scripts of the
`check-release` and `publish-release` actions next to this one (as in every
checkout of the repository that holds them).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import types
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

TITLE = "Release image"

Runner = Callable[[Sequence[str]], str]
# Sort key of a version, as publish-release computes it (`parse_version`)
Version = tuple[int, int, int, int, int]


def _load(name: str, path: Path) -> types.ModuleType:
    """Load the script of another action as a module.

    The actions' directories aren't packages, and `python3 -I` leaves this
    script's directory out of the module search path.

    Args:
        name: Name of the module.
        path: Path of the script.

    Returns:
        The module.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    # Registered first, as dataclasses look their module up
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_ACTIONS = Path(__file__).resolve().parent.parent
# The release versions of check-release, and the version order and "latest"
# rule of publish-release: used, not copied, so that they can't drift apart
check_release = _load(
    "release_image_check_release", _ACTIONS / "check-release" / "check.py"
)
publish_release = _load(
    "release_image_publish_release", _ACTIONS / "publish-release" / "publish.py"
)

# Fully qualified image names without tag or digest, as the attestation
# needs them: a registry host (with a `.` or a port, or `localhost`), then
# path components in lower case (OCI distribution spec), e.g.,
# `docker.io/elixircloud/tesk-api` or `ghcr.io/elixir-cloud-aai/krini`
_COMPONENT = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
IMAGE = re.compile(
    r"(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?::[0-9]+)?|localhost(?::[0-9]+)?"
    r"|[A-Za-z0-9-]+:[0-9]+)"
    rf"(?:/{_COMPONENT})+",
    re.ASCII,
)
DIGEST = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
LATEST = ("auto", "false")
# Longest image tag (OCI distribution spec)
MAX_TAG_LENGTH = 128
# Time limit of each call of `gh` or `docker`, in seconds
TIMEOUT = 300
# Most writes of `latest` in one run: each is decided right before and
# checked after, and a release of the same image that runs at the same time
# can move `latest` in between
LATEST_ATTEMPTS = 3
# Errors of `docker buildx imagetools inspect` for a tag that doesn't exist:
# buildx's `<reference>: not found` as the last line, or the registry's
# MANIFEST_UNKNOWN error code (OCI distribution spec); any other error,
# whatever it says, fails
MANIFEST_UNKNOWN = re.compile(r"\bMANIFEST_UNKNOWN\b")


class ReleaseError(Exception):
    """A reason not to release the image, with what to do about it."""


@dataclass(frozen=True)
class Settings:
    """Settings of the release, from the environment of the action's steps.

    Attributes:
        image: Fully qualified image name, without tag or digest (`IMAGE`).
        digest: Digest of the image to release (`DIGEST`).
        tag: Name of the release's Git tag (`TAG`).
        prefix: Part of the tag before the version (`TAG_PREFIX`).
        latest: `auto` to tag the highest stable release `latest`, `false`
            never to (`LATEST`).
        repository: `<owner>/<repo>` whose releases decide `latest`
            (`GH_REPO`).
    """

    image: str
    digest: str
    tag: str
    prefix: str = "v"
    latest: str = "auto"
    repository: str = ""

    @property
    def version(self) -> str:
        """The release version: the tag without the prefix."""
        return str(check_release.release_version(self.tag, self.prefix))

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Settings:
        """Read and validate the settings from environment variables.

        Args:
            env: Environment variables.

        Returns:
            The settings.

        Raises:
            ReleaseError: If a required setting is missing or a setting is
                malformed.
        """
        required = ["IMAGE", "DIGEST", "TAG", "LATEST"]
        if env.get("LATEST", "").strip() != "false":
            required.append("GH_REPO")
        missing = [name for name in required if not env.get(name, "").strip()]
        if missing:
            raise ReleaseError(f"Not set: {', '.join(missing)}")
        settings = cls(
            image=env["IMAGE"].strip(),
            digest=env["DIGEST"].strip(),
            tag=env["TAG"].strip(),
            prefix=env.get("TAG_PREFIX", "").strip(),
            latest=env["LATEST"].strip(),
            repository=env.get("GH_REPO", "").strip(),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        """Check that the settings are well-formed.

        Raises:
            ReleaseError: For the first malformed setting.
        """
        checks = (
            (
                IMAGE,
                self.image,
                "image",
                (
                    "a fully qualified image name without tag or digest, e.g.,"
                    " docker.io/elixircloud/tesk-api"
                ),
            ),
            (DIGEST, self.digest, "digest", "sha256: and 64 hex digits"),
            (check_release.PREFIX, self.prefix, "tag-prefix", "e.g., v or chart-v"),
        )
        for pattern, value, name, expected in checks:
            if not pattern.fullmatch(value):
                raise ReleaseError(f"Invalid {name} '{value}': expected {expected}")
        if self.latest not in LATEST:
            raise ReleaseError(
                f"Invalid latest '{self.latest}': expected auto or false"
            )
        if self.latest == "auto" and not check_release.REPOSITORY.fullmatch(
            self.repository
        ):
            raise ReleaseError(
                f"Invalid repository '{self.repository}': expected <owner>/<repo>"
            )
        try:
            version = check_release.release_version(self.tag, self.prefix)
        except check_release.CheckError as error:
            raise ReleaseError(str(error)) from error
        if len(version) > MAX_TAG_LENGTH:
            raise ReleaseError(
                f"Version '{version}' is longer than an image tag may be"
                f" ({MAX_TAG_LENGTH} characters)"
            )


def _run(program: str, args: Sequence[str]) -> str:
    """Run a program and return its standard output.

    Args:
        program: Name of the program, e.g., `docker`.
        args: Its arguments.

    Returns:
        The standard output.

    Raises:
        ReleaseError: If the program fails, with its standard error, or
            doesn't finish within `TIMEOUT`.
    """
    command = [program, *args]
    try:
        # An argument list without a shell, of a fixed program (`gh` or
        # `docker`), with validated settings: nothing is interpreted
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            command, capture_output=True, text=True, check=False, timeout=TIMEOUT
        )
    except subprocess.TimeoutExpired as error:
        raise ReleaseError(
            f"{shlex.join(command)} didn't finish within {TIMEOUT} seconds"
        ) from error
    if result.returncode != 0:
        raise ReleaseError(f"{shlex.join(command)} failed: {result.stderr.strip()}")
    return result.stdout


def _docker(args: Sequence[str]) -> str:
    """Run Docker (see `_run`).

    Args:
        args: Arguments of `docker`.

    Returns:
        The standard output.
    """
    return _run("docker", args)


def _gh(args: Sequence[str]) -> str:
    """Run the GitHub CLI (see `_run`).

    Args:
        args: Arguments of `gh`.

    Returns:
        The standard output.
    """
    return _run("gh", args)


def tag_digest(reference: str, docker: Runner) -> str | None:
    """Return the digest that an image tag (or digest) points to.

    Args:
        reference: Image name and tag or digest, e.g.,
            `docker.io/o/i:1.2.0`.
        docker: Runs Docker.

    Returns:
        The digest of the manifest (or index); `None` if it doesn't exist.

    Raises:
        ReleaseError: If the registry can't be read (any error but a
            missing tag, so that an error never passes as "not released"),
            or the response has no digest.
    """
    args = [
        "buildx",
        "imagetools",
        "inspect",
        reference,
        "--format",
        "{{json .Manifest}}",
    ]
    try:
        output = docker(args)
    except ReleaseError as error:
        last = str(error).rstrip().rsplit("\n", 1)[-1]
        if last.endswith(f"{reference}: not found") or MANIFEST_UNKNOWN.search(
            str(error)
        ):
            return None
        raise ReleaseError(f"Could not read {reference}: {error}") from error
    try:
        digest = json.loads(output).get("digest")
    except (json.JSONDecodeError, AttributeError) as error:
        raise ReleaseError(f"Unexpected manifest of {reference}: {output!r}") from error
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ReleaseError(f"Unexpected digest of {reference}: {digest!r}")
    return digest


def check(settings: Settings, docker: Runner = _docker) -> dict[str, str]:
    """Check that the version's image tag is free or points to the digest.

    Args:
        settings: The settings.
        docker: Runs Docker.

    Returns:
        The outputs: `version`.

    Raises:
        ReleaseError: If the digest isn't in the image's repository, the
            version's tag points to another digest, or the registry can't be
            read.
    """
    source = f"{settings.image}@{settings.digest}"
    if tag_digest(source, docker) != settings.digest:
        raise ReleaseError(
            f"{source} doesn't exist: push the image by digest first, to this"
            " image name"
        )
    reference = f"{settings.image}:{settings.version}"
    current = tag_digest(reference, docker)
    if current is not None and current != settings.digest:
        raise ReleaseError(
            f"{reference} already points to {current}, not to {settings.digest}:"
            " published versions never move (e.g., after re-running all jobs,"
            " which builds a new digest); re-run only the failed jobs, or"
            " release a new version"
        )
    if current is not None:
        print(
            f"::notice title={TITLE}::{reference} already points to the digest"
            " (an earlier attempt of this release)",
            file=sys.stderr,
        )
    return {"version": settings.version}


def _published(settings: Settings, gh: Runner) -> list[dict[str, object]]:
    """Return the published releases of the tag's prefix, by version.

    Args:
        settings: The settings.
        gh: Runs the GitHub CLI.

    Returns:
        The published releases (no drafts) whose tag is the prefix and a
        version as publish-release reads it (see `_version`; e.g., `1.2.0`,
        `2.0`), each as `publish-release` reads them, with the version as
        `tag_name`. From 1.0.0, `prerelease` is GitHub's flag; below, it is
        set from the version (if it has a pre-release), as `publish-release`
        flags every release below 1.0.0, so that its `is_latest` compares
        stable versions below 1.0.0 too (see `latest_decision`).

    Raises:
        ReleaseError: If the releases can't be read.
    """
    output = gh(
        [
            "api",
            "--paginate",
            "--slurp",
            f"repos/{settings.repository}/releases?per_page=100",
        ]
    )
    try:
        pages = json.loads(output)
        releases = [release for page in pages for release in page]
        published = [
            (str(r["tag_name"]), bool(r.get("prerelease")))
            for r in releases
            if not r.get("draft")
        ]
    except (json.JSONDecodeError, TypeError, KeyError) as error:
        raise ReleaseError(f"Unexpected list of releases: {error}") from error
    return [
        {
            "tag_name": version,
            # From 1.0.0, GitHub's flag (as publish-release reads it); below,
            # the version's, as publish-release flags every 0.x release
            "prerelease": prerelease if key[0] >= 1 else not _is_stable(version),
            "draft": False,
        }
        for name, prerelease in published
        if (version := _version(name, settings.prefix))
        and (key := publish_release.parse_version(version)) is not None
    ]


def _version(name: str, prefix: str) -> str:
    """Return the version of a tag with the prefix, if it has one.

    Args:
        name: Name of a tag.
        prefix: Part of the tag before the version.

    Returns:
        The tag without the prefix; empty if the tag doesn't start with the
        prefix or another `v` follows it (another series, e.g., `v1.2.0`
        with an empty prefix).
    """
    if not name.startswith(prefix):
        return ""
    version = name[len(prefix) :]
    return "" if version.lower().startswith("v") else version


def _is_stable(version: str) -> bool:
    """Return whether a version is a release version without a pre-release.

    Args:
        version: A version, e.g., `1.2.0`, `2.0` or `1.2.0rc1`.

    Returns:
        Whether it is a version as publish-release reads it, without a
        leading `v` and without a pre-release (`a`, `alpha`, `b`, `beta`,
        `rc`); major version 0 included.
    """
    key = publish_release.parse_version(version)
    # Rank of "no pre-release" in publish-release's version keys
    stable = publish_release.parse_version("0.0.0")[3]
    return (
        not version.lower().startswith("v") and key is not None and (key[3] == stable)
    )


@dataclass(frozen=True)
class Decision:
    """A decision on `latest` (see `latest_decision`).

    Attributes:
        latest: Whether the release's image becomes `latest`.
        reason: Why, for the log.
        higher: If not, the version of the highest completed stable release
            above this one (published, or tagged in the registry), if there
            is one.
    """

    latest: bool
    reason: str
    higher: str | None = None


def _highest_published(
    version: str, releases: list[dict[str, object]]
) -> tuple[Version, str] | None:
    """Return the highest published stable release above a version.

    Args:
        version: The release version.
        releases: The published releases (see `_published`).

    Returns:
        Its version key and version; `None` if, by publish-release's rule
        (`is_latest`, its own code), the version is the latest release.
    """
    if publish_release.is_latest(version, False, releases):
        return None
    key = publish_release.parse_version(version)
    # The same filter as publish-release's rule
    return max(
        (other_key, str(r["tag_name"]))
        for r in releases
        if not r["prerelease"]
        and (other_key := publish_release.parse_version(str(r["tag_name"]))) > key
    )


def _highest_pending(
    settings: Settings, floor: Version, released: set[str], gh: Runner, docker: Runner
) -> str | None:
    """Return the highest unpublished stable version above a floor with image.

    Args:
        settings: The settings.
        floor: Version key that the version must exceed.
        released: Versions of the published releases.
        gh: Runs the GitHub CLI.
        docker: Runs Docker.

    Returns:
        The highest version of a tag with the prefix, above the floor, without
        published release, whose image tag exists (e.g., a release that is
        still running, or failed after tagging its image); `None` if there is
        none.
    """
    names = gh(
        [
            "api",
            "--paginate",
            f"repos/{settings.repository}/git/matching-refs/tags",
            "--jq",
            '.[].ref | ltrimstr("refs/tags/")',
        ]
    ).split()
    pending = sorted(
        (other_key, other)
        for name in names
        if (other := _version(name, settings.prefix))
        and other not in released
        and _is_stable(other)
        and (other_key := publish_release.parse_version(other)) > floor
    )
    for _, other in reversed(pending):
        if tag_digest(f"{settings.image}:{other}", docker) is not None:
            return str(other)
    return None


def latest_decision(
    settings: Settings, gh: Runner = _gh, docker: Runner = _docker
) -> Decision:
    """Decide whether the release's image becomes `latest`.

    The rule of `publish-release` (`is_latest`, the same code): `latest` if
    no published release has a higher version, among the stable versions
    (no pre-release). Unlike GitHub releases, whose pre-release flag
    `publish-release` sets for all versions below 1.0.0, stable versions
    below 1.0.0 count, so that repositories before 1.0.0 have a `latest`
    image. Higher stable versions whose release is not published (e.g., a
    release still running, or one that failed after tagging its image)
    count if their image tag exists: their image is released, and a
    release of a lower version that runs in between mustn't move `latest`
    back. Higher tags without image tag (e.g., a release that failed before
    it) don't count.

    Args:
        settings: The settings.
        gh: Runs the GitHub CLI.
        docker: Runs Docker.

    Returns:
        The decision.

    Raises:
        ReleaseError: If the releases, tags or image tags can't be read.
    """
    version = settings.version
    if settings.latest == "false":
        return Decision(False, "latest: false")
    if not _is_stable(version):
        return Decision(False, f"{version} is a pre-release")
    releases = _published(settings, gh)
    published = _highest_published(version, releases)
    floor = (
        publish_release.parse_version(version) if published is None else published[0]
    )
    released = {str(r["tag_name"]) for r in releases}
    pending = _highest_pending(settings, floor, released, gh, docker)
    if pending is not None:
        return Decision(
            False,
            f"{pending} is tagged in the registry, but its release is not published",
            pending,
        )
    if published is not None:
        return Decision(False, "a published release has a higher version", published[1])
    return Decision(True, "highest stable release")


def _copy(settings: Settings, reference: str, digest: str, docker: Runner) -> None:
    """Point an image tag to a digest of the image.

    Args:
        settings: The settings.
        reference: Image name and tag.
        digest: Digest in the image's repository.
        docker: Runs Docker.

    Raises:
        ReleaseError: If the tag can't be set.
    """
    # Copy the source as is: by default, buildx wraps a single manifest in a
    # new index, with another digest
    docker(
        [
            "buildx",
            "imagetools",
            "create",
            "--prefer-index=false",
            "--tag",
            reference,
            f"{settings.image}@{digest}",
        ]
    )


def _tag(settings: Settings, reference: str, docker: Runner) -> None:
    """Point an image tag to the digest, and check that it does.

    Args:
        settings: The settings.
        reference: Image name and tag.
        docker: Runs Docker.

    Raises:
        ReleaseError: If the tag can't be set, or doesn't point to the digest
            afterwards.
    """
    _copy(settings, reference, settings.digest, docker)
    actual = tag_digest(reference, docker)
    if actual != settings.digest:
        raise ReleaseError(f"{reference} points to {actual}, not to {settings.digest}")


def _check_version(settings: Settings, docker: Runner) -> None:
    """Check that the version's image tag still points to the digest.

    Args:
        settings: The settings.
        docker: Runs Docker.

    Raises:
        ReleaseError: If it doesn't (another run of the same version, with
            another digest, tagged it meanwhile).
    """
    reference = f"{settings.image}:{settings.version}"
    actual = tag_digest(reference, docker)
    if actual != settings.digest:
        raise ReleaseError(
            f"{reference} points to {actual}, not to {settings.digest}: another"
            " release of this version moved it; run the release jobs of one"
            " image in a concurrency group"
        )


def _latest_target(
    settings: Settings, decision: Decision, docker: Runner
) -> str | None:
    """Return the digest that `latest` should point to after this run wrote it.

    Args:
        settings: The settings.
        decision: The latest decision.
        docker: Runs Docker.

    Returns:
        This release's digest if it is `latest`; else the digest of the
        higher release that completed meanwhile; `None` if that release has
        no image tag.
    """
    if decision.latest:
        return settings.digest
    if decision.higher is None:
        # Only `latest: false` and pre-releases, which never get here
        raise ReleaseError(f"Unexpected decision on latest: {decision.reason}")
    return tag_digest(f"{settings.image}:{decision.higher}", docker)


def _set_latest(settings: Settings, gh: Runner, docker: Runner) -> bool:
    """Tag the digest `latest` if it is the highest stable release.

    `latest` is decided right before each write, and checked after it: a
    release of the same image that runs at the same time can decide before
    this one tags its version and write `latest` after this one. If a
    higher release is completed by then (see `latest_decision`), `latest`
    is pointed to its digest instead; if `latest` was moved to another
    digest otherwise, it is pointed back. Releases that aren't `latest`
    when they first decide never write it. The version's image tag is
    checked again each time, so that a run never ends with `latest` on a
    digest that its version tag no longer names.

    Args:
        settings: The settings.
        gh: Runs the GitHub CLI.
        docker: Runs Docker.

    Returns:
        Whether `latest` points to the digest in the end.

    Raises:
        ReleaseError: If the releases, tags or image tags can't be read, a
            tag can't be set, the version's tag was moved, or `latest` still
            points elsewhere after `LATEST_ATTEMPTS` writes.
    """
    reference = f"{settings.image}:latest"
    decision = latest_decision(settings, gh, docker)
    print(
        f"::notice title={TITLE}::latest {'set' if decision.latest else 'not set'}:"
        f" {decision.reason}",
        file=sys.stderr,
    )
    if not decision.latest:
        return False
    writes = 0
    while True:
        try:
            _check_version(settings, docker)
        except ReleaseError:
            # Another run of this version moved its tag; if this run's write
            # of `latest` came after that run's, `latest` follows the tag
            if writes and tag_digest(reference, docker) == settings.digest:
                moved = tag_digest(f"{settings.image}:{settings.version}", docker)
                if moved is not None:
                    _copy(settings, reference, moved, docker)
            raise
        expected = _latest_target(settings, decision, docker)
        current = tag_digest(reference, docker)
        if expected is None:
            print(
                f"::warning title={TITLE}::{decision.higher} became latest"
                f" meanwhile ({decision.reason}), but has no image tag in"
                f" {settings.image}: {reference} left as it is",
                file=sys.stderr,
            )
            return current == settings.digest
        if current == expected:
            return expected == settings.digest
        if writes == LATEST_ATTEMPTS:
            raise ReleaseError(
                f"{reference} points to {current}, not to {expected}, after"
                f" {LATEST_ATTEMPTS} attempts: another release of {settings.image}"
                " keeps moving it; run the release jobs of one image in a"
                " concurrency group"
            )
        if writes:
            target = settings.version if decision.latest else decision.higher
            print(
                f"::notice title={TITLE}::{reference} points to {current}, set it"
                f" to {target} ({expected}): {decision.reason}",
                file=sys.stderr,
            )
        _copy(settings, reference, expected, docker)
        writes += 1
        decision = latest_decision(settings, gh, docker)


def tag(
    settings: Settings, gh: Runner = _gh, docker: Runner = _docker
) -> dict[str, str]:
    """Tag the digest with the version and, if it is the highest, `latest`.

    Args:
        settings: The settings.
        gh: Runs the GitHub CLI.
        docker: Runs Docker.

    Returns:
        The outputs: `version`, `latest` (`true` or `false`) and `tags` (the
        image references, space-separated).

    Raises:
        ReleaseError: If the version's tag points to another digest by now
            (see `check`), a tag can't be set, or doesn't point to the digest
            afterwards.
    """
    # Again, right before tagging: another run may have tagged the version
    # since the first check (attesting and signing take minutes)
    check(settings, docker)
    references = [f"{settings.image}:{settings.version}"]
    _tag(settings, references[0], docker)
    # Decided once the version is tagged, so that a concurrent release of a
    # lower version sees it (see `latest_decision`), and again right before
    # each write of `latest` and after it (see `_set_latest`)
    latest = _set_latest(settings, gh, docker)
    if latest:
        references.append(f"{settings.image}:latest")
    return {
        "version": settings.version,
        "latest": str(latest).lower(),
        "tags": " ".join(references),
    }


def _annotation(message: str) -> str:
    """Return an error annotation, with the message escaped.

    Args:
        message: The message, possibly over several lines.

    Returns:
        The workflow command.
    """
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::error title={TITLE}::{escaped}"


def main(
    argv: Sequence[str] | None = None,
    env: dict[str, str] | None = None,
    gh: Runner = _gh,
    docker: Runner = _docker,
) -> int:
    """Run a command (see the module's docstring).

    Args:
        argv: Command-line arguments, without the program name; those of the
            process if `None`.
        env: Environment variables; those of the process if `None`.
        gh: Runs the GitHub CLI.
        docker: Runs Docker.

    Returns:
        The exit status: 0 on success, 1 on any error.
    """
    parser = argparse.ArgumentParser(description="Check and tag a release image.")
    parser.add_argument("command", choices=("check", "tag"))
    args = parser.parse_args(argv)
    env = dict(os.environ) if env is None else env
    try:
        settings = Settings.from_env(env)
        if args.command == "check":
            outputs = check(settings, docker)
        else:
            outputs = tag(settings, gh, docker)
    except ReleaseError as error:
        print(_annotation(str(error)), file=sys.stderr)
        return 1
    lines = "".join(f"{name}={value}\n" for name, value in outputs.items())
    print(lines, end="")
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as file:
            file.write(lines)
    return 0


if __name__ == "__main__":  # pragma: no cover (run in a subprocess test)
    sys.exit(main())
