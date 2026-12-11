#!/usr/bin/env python3
"""Check a repository against the organisation's repository policy.

Runs the repo-policy engine (installed by the action's first step) for one
repository, at one gate and tier, and turns its results into annotations
and a step summary (see this action's README). The check fails on:

1. gaps, expired exceptions, and statuses the script doesn't know;
2. items that weren't checked for any reason other than the run's tier
   (e.g., a failed API call); items that need a higher tier than the run
   has (e.g., `admin` in a run with `GITHUB_TOKEN`) are listed in a notice
   instead, as they are left to the organisation's sweep;
3. an invalid spec or invalid arguments, or output the script can't read.

Private items (`visibility: private`) never appear by name or with details,
because the logs and summaries of public repositories are public: failing
ones are only counted. The engine's full results go to a file in
`RUNNER_TEMP`, which is removed afterwards. The outputs `failed` (the IDs
of the failing public items) and `failed-private` (the number of failing
private items) go to `GITHUB_OUTPUT`.

The settings are read from the environment (see `Settings`). Needs Python
3.10 or later; only the standard library is used.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TITLE = "Check policy"
GATES = ("release", "align", "all")
TIERS = ("files", "public", "admin")
REPO = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)
FAILING = ("gap", "exception-expired")
# Statuses that pass; any other status fails, also one a newer engine adds
PASSING = ("ok", "n/a", "excepted")
# Why the engine didn't check an item that needs a higher tier than the run
HIGHER_TIER = re.compile(r"needs tier (public|admin)")

Runner = Callable[[Sequence[str]], int]


class CheckError(Exception):
    """A reason the check can't run."""


@dataclass(frozen=True)
class Settings:
    """Settings of the check, from the environment of the action's step.

    Attributes:
        engine: Path of the engine's `repo-policy` executable (`ENGINE`).
        spec: The spec: a file path or `gh:<owner>/<repo>/<path>@<ref>`
            (`SPEC`).
        repo: Name of the repository in the spec's organisation (`REPO`).
        gate: `release`, `align` or `all` (`GATE`).
        tier: `files`, `public` or `admin` (`TIER`).
        clone: Path of a clone for the file checks; empty to read files
            through the API (`CLONE`).
        paths_from: Base ref; only items whose paths the clone changed
            against it (`PATHS_FROM`); empty for all items.
        temp: Directory for the results file (`RUNNER_TEMP`).
        summary: The step summary file (`GITHUB_STEP_SUMMARY`), or empty.
        output: The step's outputs file (`GITHUB_OUTPUT`), or empty.
    """

    engine: str
    spec: str
    repo: str
    gate: str
    tier: str
    clone: str
    paths_from: str
    temp: str
    summary: str
    output: str = ""

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Settings:
        """Read and validate the settings from environment variables.

        Args:
            env: Environment variables.

        Returns:
            The settings.

        Raises:
            CheckError: If a required setting is missing or malformed.
        """
        required = ("ENGINE", "SPEC", "REPO", "GATE", "TIER")
        missing = [name for name in required if not env.get(name, "").strip()]
        if missing:
            raise CheckError(f"Not set: {', '.join(missing)}")
        settings = cls(
            engine=env["ENGINE"].strip(),
            spec=env["SPEC"].strip(),
            repo=env["REPO"].strip(),
            gate=env["GATE"].strip(),
            tier=env["TIER"].strip(),
            clone=env.get("CLONE", "").strip(),
            paths_from=env.get("PATHS_FROM", "").strip(),
            temp=env.get("RUNNER_TEMP", "").strip() or tempfile.gettempdir(),
            summary=env.get("GITHUB_STEP_SUMMARY", "").strip(),
            output=env.get("GITHUB_OUTPUT", "").strip(),
        )
        if not REPO.fullmatch(settings.repo):
            raise CheckError(
                f"Invalid repo '{settings.repo}': expected a repository name without owner"
            )
        if settings.gate not in GATES:
            raise CheckError(f"Invalid gate '{settings.gate}': expected one of {', '.join(GATES)}")
        if settings.tier not in TIERS:
            raise CheckError(f"Invalid tier '{settings.tier}': expected one of {', '.join(TIERS)}")
        if settings.paths_from and not settings.clone:
            raise CheckError("paths-from needs clone")
        if settings.tier == "files" and not settings.clone:
            raise CheckError("tier files needs clone")
        return settings

    def command(self, out: str) -> list[str]:
        """Return the engine's command line.

        Values are passed as `--name=value`, so that none can be read as an
        option.

        Args:
            out: The results file.

        Returns:
            The command line.
        """
        args = [
            self.engine,
            "check",
            f"--spec={self.spec}",
            f"--repo={self.repo}",
            f"--gate={self.gate}",
            f"--tier={self.tier}",
            "--format=json",
            f"--out={out}",
        ]
        if self.clone:
            args.append(f"--clone={self.clone}")
        if self.paths_from:
            args.append(f"--paths-from={self.paths_from}")
        return args


def _run(args: Sequence[str]) -> int:
    """Run the engine; its standard output and error pass through.

    Args:
        args: The command line.

    Returns:
        The exit status.
    """
    return subprocess.run(list(args), check=False).returncode


def _escape(text: str, properties: bool = False) -> str:
    """Escape text for a workflow command.

    Args:
        text: The text.
        properties: Whether the text is a property value (such as `title`),
            which also needs `:` and `,` escaped.

    Returns:
        The escaped text.
    """
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if properties:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def annotation(level: str, message: str, title: str = TITLE) -> str:
    """Return an annotation.

    Args:
        level: `error`, `warning` or `notice`.
        message: The message.
        title: The title.

    Returns:
        The workflow command.
    """
    return f"::{level} title={_escape(title, properties=True)}::{_escape(message)}"


def read_results(path: Path) -> dict[str, Any]:
    """Read the engine's JSON results.

    Args:
        path: The results file.

    Returns:
        The results document.

    Raises:
        CheckError: If the file is missing or not the engine's results.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CheckError(f"Unexpected output of the engine: {error}") from error
    if (
        not isinstance(data, dict)
        or data.get("format") != "repo-policy-results"
        or not isinstance(data.get("results"), list)
    ):
        raise CheckError("Unexpected output of the engine: not repo-policy results")
    return data


def _plural(count: int, word: str) -> str:
    """Return a count with a noun.

    Args:
        count: The count.
        word: The noun in the singular.

    Returns:
        E.g., `1 item` or `2 items`.
    """
    return f"{count} {word}{'' if count == 1 else 's'}"


def _cell(text: str) -> str:
    """Escape text for a Markdown table cell.

    Args:
        text: The text.

    Returns:
        The text with `|` escaped and line breaks as spaces.
    """
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


@dataclass
class Outcome:
    """What the results mean for the check.

    Attributes:
        lines: The annotations.
        rows: The summary rows (public items only).
        failed: The IDs of the failing public items.
        hidden: The number of failing private items.
    """

    lines: list[str]
    rows: list[str]
    failed: list[str]
    hidden: int


def evaluate(data: dict[str, Any]) -> Outcome:
    """Turn the engine's results into annotations and summary rows.

    Args:
        data: The results document.

    Returns:
        The outcome.
    """
    lines: list[str] = []
    rows: list[str] = []
    failed: list[str] = []
    hidden = 0
    higher: list[str] = []
    higher_hidden = 0
    for entry in data["results"]:
        item = str(entry.get("item"))
        title = str(entry.get("title"))
        status = str(entry.get("status"))
        details = [str(detail) for detail in entry.get("details") or []]
        public = entry.get("visibility") == "public"
        if status == "not-checked" and details and all(map(HIGHER_TIER.fullmatch, details)):
            if public:
                higher.append(item)
            else:
                higher_hidden += 1
            status = "higher tier"
        elif status not in PASSING:
            if not public:
                hidden += 1
                continue
            failed.append(item)
            if status == "not-checked":
                prefix = "not checked: "
            elif status in FAILING:
                prefix = ""
            else:
                prefix = f"unknown status {status}: "
            lines.append(annotation("error", f"{title}: {prefix}{'; '.join(details)}", item))
        elif status == "excepted" and public:
            exception = entry.get("exception") or {}
            lines.append(
                annotation(
                    "notice",
                    f"{title}: excepted until {exception.get('expires')}"
                    f" ({exception.get('reason')})",
                    item,
                )
            )
        if public:
            rows.append(f"| `{item}` | {status} | {_cell('; '.join(details))} |")
    if hidden:
        lines.append(
            annotation(
                "error",
                f"{_plural(hidden, 'private item')} failed or wasn't checked; the details are "
                "only in the organisation's private policy report",
            )
        )
    if higher or higher_hidden:
        count = len(higher) + higher_hidden
        names = ", ".join(higher)
        private = f" and {_plural(higher_hidden, 'private item')}" if higher_hidden else ""
        verb = "needs" if count == 1 else "need"
        lines.append(
            annotation(
                "notice",
                f"{_plural(count, 'item')} {verb} a higher tier than this run's, left to "
                f"the organisation's sweep: {names or '-'}{private}",
            )
        )
    for entry in data.get("expiring") or []:
        if entry.get("visibility") != "public":
            continue
        lines.append(
            annotation(
                "warning",
                f"{entry.get('kind')} expires on {entry.get('expires')}"
                f" (in {entry.get('days_left')} days)",
                str(entry.get("item")),
            )
        )
    return Outcome(lines, rows, failed, hidden)


def _summary(settings: Settings, rows: list[str], failed: bool) -> str:
    """Render the step summary.

    Args:
        settings: The settings.
        rows: The table rows of public items.
        failed: Whether the check failed.

    Returns:
        The Markdown.
    """
    verdict = "failed" if failed else "passed"
    head = [
        f"## Repository policy: {settings.repo} ({verdict})",
        "",
        f"Gate `{settings.gate}`, tier `{settings.tier}`, spec `{settings.spec}`. "
        "Private items are left out.",
        "",
    ]
    if not rows:
        return "\n".join([*head, "No public items in scope."]) + "\n"
    return "\n".join([*head, "| Item | Status | Details |", "|---|---|---|", *rows]) + "\n"


def main(env: dict[str, str] | None = None, run: Runner = _run) -> int:
    """Check the repository (see the module's docstring).

    Args:
        env: Environment variables; those of the process if `None`.
        run: Runs the engine and returns its exit status.

    Returns:
        The exit status: 0 if the check passed, 1 otherwise.
    """
    env = dict(os.environ) if env is None else env
    try:
        settings = Settings.from_env(env)
    except CheckError as error:
        print(annotation("error", str(error)), file=sys.stderr)
        return 1
    descriptor, name = tempfile.mkstemp(prefix="check-policy-", suffix=".json", dir=settings.temp)
    os.close(descriptor)
    out = Path(name)
    try:
        out.unlink()
        status = run(settings.command(str(out)))
        # 0: no gaps; 1: gaps; 3: something not checked. Others: no results
        if status not in (0, 1, 3):
            print(
                annotation("error", f"The engine failed (exit status {status})"),
                file=sys.stderr,
            )
            return 1
        data = read_results(out)
    except CheckError as error:
        print(annotation("error", str(error)), file=sys.stderr)
        return 1
    finally:
        out.unlink(missing_ok=True)
    outcome = evaluate(data)
    lines = list(outcome.lines)
    failed = bool(outcome.failed or outcome.hidden)
    # The exit status and the results must agree, e.g., after an engine
    # update that reports a failure in a way this script doesn't read
    if status == 1 and not failed:
        lines.append(annotation("error", "The engine reported gaps (exit status 1)"))
        failed = True
    unchecked = any(entry.get("status") == "not-checked" for entry in data["results"])
    if status == 3 and not unchecked:
        lines.append(annotation("error", "The engine reported unchecked items (exit status 3)"))
        failed = True
    for line in lines:
        print(line, file=sys.stderr)
    if settings.summary:
        with open(settings.summary, "a", encoding="utf-8") as file:
            file.write(_summary(settings, outcome.rows, failed))
    if settings.output:
        with open(settings.output, "a", encoding="utf-8") as file:
            file.write(f"failed={' '.join(outcome.failed)}\nfailed-private={outcome.hidden}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
