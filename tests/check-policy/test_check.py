"""Tests of the script of the `check-policy` action (`check.py`)."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "actions/check-policy/check.py"


def _load(name: str, path: Path) -> types.ModuleType:
    """Load a script of an action as a module (the directories aren't packages).

    Args:
        name: Name of the module.
        path: Path of the script.

    Returns:
        The module.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


check = _load("check_policy", SCRIPT)


def result(
    item: str,
    status: str,
    details: Sequence[str] = (),
    visibility: str = "public",
    **extra: Any,
) -> dict[str, Any]:
    """Return one result of the engine's JSON output.

    Args:
        item: The item ID.
        status: The status.
        details: The details.
        visibility: `public` or `private`.
        **extra: Other keys (e.g., `exception`).

    Returns:
        The result.
    """
    return {
        "repo": "r",
        "item": item,
        "title": f"Title of {item}",
        "status": status,
        "details": list(details),
        "tier": "files",
        "release_blocking": True,
        "visibility": visibility,
        "fix": {"class": "maintainer"},
        "exception": None,
        "note": None,
    } | extra


def output(results: list[dict[str, Any]], expiring: list[dict[str, Any]] | None = None) -> str:
    """Return the engine's JSON output with these results.

    Args:
        results: The results.
        expiring: Exceptions and confirmations that expire soon.

    Returns:
        The JSON text.
    """
    return json.dumps(
        {
            "format": "repo-policy-results",
            "version": 1,
            "org": "o",
            "spec": "spec.yaml",
            "date": "2026-12-10",
            "gate": "release",
            "tier": "public",
            "public_only": False,
            "results": results,
            "expiring": expiring or [],
        }
    )


class Engine:
    """A stand-in for the engine: records the call, writes the output file."""

    def __init__(self, text: str | None, status: int = 0, stderr: str = "") -> None:
        """Set what the engine writes and returns.

        Args:
            text: The JSON to write to `--out`; `None` to write nothing.
            status: The exit status.
            stderr: What the engine prints to standard error.
        """
        self.text = text
        self.status = status
        self.stderr = stderr
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> int:
        """Run the stand-in.

        Args:
            args: The command line.

        Returns:
            The exit status.
        """
        self.calls.append(list(args))
        out = next(a.split("=", 1)[1] for a in args if a.startswith("--out="))
        if self.text is not None:
            Path(out).write_text(self.text, encoding="utf-8")
        if self.stderr:
            print(self.stderr, file=sys.stderr)
        return self.status


class CheckTest(unittest.TestCase):
    """The script, against a stand-in for the engine."""

    def setUp(self) -> None:
        """Create a scratch directory and the default environment."""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.summary = self.dir / "summary.md"
        self.env = {
            "ENGINE": "/engine/bin/repo-policy",
            "SPEC": "gh:o/.github/policy/repo-policy.yaml@main",
            "REPO": "r",
            "GATE": "release",
            "TIER": "public",
            "CLONE": "",
            "PATHS_FROM": "",
            "RUNNER_TEMP": str(self.dir),
            "GITHUB_STEP_SUMMARY": str(self.summary),
        }

    def run_check(self, engine: Engine, **env: str) -> tuple[int, str, str]:
        """Run the script's main function.

        Args:
            engine: The stand-in for the engine.
            **env: Environment variables to set (in addition to the defaults).

        Returns:
            The exit status, standard output and standard error.
        """
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = check.main(self.env | env, run=engine)
        return status, out.getvalue(), err.getvalue()

    def test_command_line(self) -> None:
        """The engine gets every setting, as `--name=value`."""
        engine = Engine(output([]))
        status, _, _ = self.run_check(engine, CLONE=".", PATHS_FROM="origin/dev", TIER="files")
        self.assertEqual(status, 0)
        args = engine.calls[0]
        self.assertEqual(args[:2], ["/engine/bin/repo-policy", "check"])
        for expected in (
            "--spec=gh:o/.github/policy/repo-policy.yaml@main",
            "--repo=r",
            "--gate=release",
            "--tier=files",
            "--format=json",
            "--clone=.",
            "--paths-from=origin/dev",
        ):
            self.assertIn(expected, args)

    def test_no_clone_no_paths(self) -> None:
        """Without a clone, the engine gets neither `--clone` nor `--paths-from`."""
        engine = Engine(output([]))
        self.run_check(engine)
        self.assertFalse(
            [a for a in engine.calls[0] if a.startswith(("--clone", "--paths-from"))]
        )

    def test_results_file_removed(self) -> None:
        """The results (with private items) don't stay on the runner."""
        engine = Engine(output([result("a.b", "ok")]))
        self.run_check(engine)
        out = next(a.split("=", 1)[1] for a in engine.calls[0] if a.startswith("--out="))
        self.assertTrue(out.startswith(str(self.dir)))
        self.assertFalse(Path(out).exists())

    def test_all_ok(self) -> None:
        """Only passing and excluded items: success, and a summary."""
        engine = Engine(output([result("a.b", "ok"), result("c.d", "n/a")]))
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 0)
        self.assertNotIn("::error", err)
        self.assertIn("| `a.b` | ok |", self.summary.read_text(encoding="utf-8"))

    def test_public_gap(self) -> None:
        """A public gap fails, with the item, its title and details."""
        engine = Engine(
            output([result("ci.gate", "gap", ["gate missing", "no name"])]), status=1
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertIn("::error title=ci.gate::Title of ci.gate: gate missing; no name", err)

    def test_expired_exception(self) -> None:
        """An expired exception fails like a gap."""
        engine = Engine(output([result("a.b", "exception-expired", ["x"])]), status=1)
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertIn("::error title=a.b::", err)

    def test_private_gap(self) -> None:
        """A private gap fails without its name or details."""
        engine = Engine(
            output([result("env.release", "gap", ["secret detail"], visibility="private")]),
            status=1,
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertNotIn("env.release", err)
        self.assertNotIn("secret detail", err)
        self.assertIn("1 private item failed", err)
        summary = self.summary.read_text(encoding="utf-8")
        self.assertNotIn("env.release", summary)
        self.assertNotIn("secret detail", summary)

    def test_higher_tier(self) -> None:
        """Items above the run's tier don't fail; a notice counts them."""
        engine = Engine(
            output(
                [
                    result("a.pub", "not-checked", ["needs tier admin"]),
                    result("a.priv", "not-checked", ["needs tier admin"], visibility="private"),
                ]
            ),
            status=3,
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 0)
        self.assertNotIn("::error", err)
        self.assertIn("::notice title=Check policy::2 items need a higher tier", err)
        self.assertIn("a.pub", err)
        self.assertNotIn("a.priv", err)

    def test_not_checked_other(self) -> None:
        """An item not checked for another reason fails."""
        engine = Engine(output([result("a.b", "not-checked", ["HTTP 502"])]), status=3)
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertIn("::error title=a.b::Title of a.b: not checked: HTTP 502", err)

    def test_private_not_checked_other(self) -> None:
        """A private item not checked for another reason fails, without details."""
        engine = Engine(
            output([result("a.b", "not-checked", ["HTTP 502"], visibility="private")]),
            status=3,
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertNotIn("HTTP 502", err)
        self.assertIn("1 private item failed or wasn't checked", err)

    def test_excepted_and_expiring(self) -> None:
        """Exceptions are notices, expiring ones warnings; neither fails."""
        exception = {"reason": "why", "decision": "D-1", "expires": "2026-12-20"}
        engine = Engine(
            output(
                [result("a.b", "excepted", ["gap"], exception=exception)],
                expiring=[
                    {
                        "repo": "r",
                        "item": "a.b",
                        "kind": "exception",
                        "expires": "2026-12-20",
                        "days_left": 10,
                        "visibility": "public",
                    },
                    {
                        "repo": "r",
                        "item": "p.q",
                        "kind": "confirmation",
                        "expires": "2026-12-20",
                        "days_left": 10,
                        "visibility": "private",
                    },
                ],
            )
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 0)
        self.assertIn("::notice title=a.b::Title of a.b: excepted until 2026-12-20 (why)", err)
        self.assertIn("::warning title=a.b::exception expires on 2026-12-20 (in 10 days)", err)
        self.assertNotIn("p.q", err)

    def test_escaping(self) -> None:
        """Annotation messages and titles are escaped."""
        engine = Engine(output([result("a.b", "gap", ["50%\nnext"])]), status=1)
        _, _, err = self.run_check(engine)
        self.assertIn("50%25%0Anext", err)
        self.assertEqual(check.annotation("error", "x", "a:b,c"), "::error title=a%3Ab%2Cc::x")

    def test_summary_escapes_pipes(self) -> None:
        """Details with `|` don't break the summary table."""
        engine = Engine(output([result("a.b", "gap", ["a | b"])]), status=1)
        self.run_check(engine)
        self.assertIn("a \\| b", self.summary.read_text(encoding="utf-8"))

    def test_no_summary_file(self) -> None:
        """Without `GITHUB_STEP_SUMMARY`, the check still runs."""
        engine = Engine(output([result("a.b", "ok")]))
        env = dict(self.env)
        del env["GITHUB_STEP_SUMMARY"]
        self.env = env
        status, _, _ = self.run_check(engine)
        self.assertEqual(status, 0)

    def test_engine_error(self) -> None:
        """An invalid spec or arguments (exit 2) fails with the engine's message."""
        engine = Engine(None, status=2, stderr="spec.yaml: invalid")
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertIn("spec.yaml: invalid", err)
        self.assertIn("::error title=Check policy::The engine failed (exit status 2)", err)

    def test_unreadable_output(self) -> None:
        """Output that isn't the engine's JSON fails."""
        for text in ("not json", json.dumps({"format": "other"}), json.dumps([])):
            with self.subTest(text=text):
                status, _, err = self.run_check(Engine(text, status=0))
                self.assertEqual(status, 1)
                self.assertIn("Unexpected output of the engine", err)

    def test_missing_output(self) -> None:
        """No output file at all fails."""
        status, _, err = self.run_check(Engine(None, status=1))
        self.assertEqual(status, 1)
        self.assertIn("Unexpected output of the engine", err)

    def test_invalid_settings(self) -> None:
        """Malformed or missing settings fail before the engine runs."""
        cases = {
            "REPO": "o/r",
            "GATE": "never",
            "TIER": "root",
            "ENGINE": "",
            "SPEC": "",
        }
        for name, value in cases.items():
            with self.subTest(name=name):
                engine = Engine(output([]))
                status, _, err = self.run_check(engine, **{name: value})
                self.assertEqual(status, 1)
                self.assertIn("::error title=Check policy::", err)
                self.assertEqual(engine.calls, [])

    def test_paths_from_needs_clone(self) -> None:
        """`paths-from` without a clone is refused."""
        engine = Engine(output([]))
        status, _, err = self.run_check(engine, PATHS_FROM="origin/dev")
        self.assertEqual(status, 1)
        self.assertIn("paths-from needs clone", err)
        self.assertEqual(engine.calls, [])

    def test_mixed_not_checked(self) -> None:
        """A higher tier plus another reason, or no reason at all, fails."""
        for details in (["needs tier admin", "HTTP 502"], []):
            with self.subTest(details=details):
                engine = Engine(output([result("a.b", "not-checked", details)]), status=3)
                status, _, err = self.run_check(engine)
                self.assertEqual(status, 1)
                self.assertIn("::error title=a.b::", err)

    def test_higher_tier_public_and_private_only(self) -> None:
        """Tier `public` counts as higher; a notice of only private items names none."""
        engine = Engine(
            output([result("a.b", "not-checked", ["needs tier public"], visibility="private")]),
            status=3,
        )
        status, _, err = self.run_check(engine, TIER="files", CLONE=".")
        self.assertEqual(status, 0)
        self.assertIn("1 item needs a higher tier", err)
        self.assertIn(": - and 1 private item", err)

    def test_higher_tier_public_and_private(self) -> None:
        """A notice of public and private items names the public ones only."""
        engine = Engine(
            output(
                [
                    result("a.b", "not-checked", ["needs tier admin"]),
                    result("p.q", "not-checked", ["needs tier admin"], visibility="private"),
                ]
            ),
            status=3,
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 0)
        self.assertIn(": a.b and 1 private item", err)
        self.assertNotIn("p.q", err)

    def test_unchecked_exit_without_unchecked_results(self) -> None:
        """Unchecked items by exit status that the results don't show fail the check."""
        status, _, err = self.run_check(Engine(output([result("a.b", "ok")]), status=3))
        self.assertEqual(status, 1)
        self.assertIn("The engine reported unchecked items (exit status 3)", err)

    def test_private_excepted_hidden(self) -> None:
        """A private exception appears neither in a notice nor in the summary."""
        exception = {"reason": "secret reason", "expires": "2027-01-01"}
        engine = Engine(
            output([result("p.q", "excepted", ["x"], visibility="private", exception=exception)])
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 0)
        self.assertNotIn("p.q", err)
        self.assertNotIn("secret reason", err)
        summary = self.summary.read_text(encoding="utf-8")
        self.assertNotIn("p.q", summary)
        self.assertIn("No public items in scope.", summary)

    def test_summary_verdict(self) -> None:
        """The summary says whether the check passed or failed."""
        self.run_check(Engine(output([result("a.b", "ok")])))
        self.assertIn("## Repository policy: r (passed)", self.summary.read_text(encoding="utf-8"))
        self.summary.unlink()
        self.run_check(Engine(output([result("a.b", "gap", ["x"])]), status=1))
        self.assertIn("## Repository policy: r (failed)", self.summary.read_text(encoding="utf-8"))

    def test_unknown_status(self) -> None:
        """A status the script doesn't know fails, hidden if private."""
        engine = Engine(
            output([result("a.b", "error", ["x"]), result("p.q", "error", visibility="private")])
        )
        status, _, err = self.run_check(engine)
        self.assertEqual(status, 1)
        self.assertIn("::error title=a.b::Title of a.b: unknown status error: x", err)
        self.assertNotIn("p.q", err)
        self.assertIn("1 private item failed", err)

    def test_exit_status_disagrees(self) -> None:
        """Gaps by exit status that the results don't show fail the check."""
        status, _, err = self.run_check(Engine(output([result("a.b", "ok")]), status=1))
        self.assertEqual(status, 1)
        self.assertIn("The engine reported gaps (exit status 1)", err)

    def test_files_tier_needs_clone(self) -> None:
        """Tier `files` without a clone is refused."""
        engine = Engine(output([]))
        status, _, err = self.run_check(engine, TIER="files")
        self.assertEqual(status, 1)
        self.assertIn("tier files needs clone", err)
        self.assertEqual(engine.calls, [])

    def test_failed_output(self) -> None:
        """The outputs list the failing public items and count the private ones."""
        github_output = self.dir / "output"
        engine = Engine(
            output(
                [
                    result("a.b", "gap", ["x"]),
                    result("c.d", "not-checked", ["HTTP 502"]),
                    result("p.q", "gap", ["secret detail"], visibility="private"),
                    result("e.f", "ok"),
                ]
            ),
            status=1,
        )
        self.run_check(engine, GITHUB_OUTPUT=str(github_output))
        self.assertEqual(
            github_output.read_text(encoding="utf-8"), "failed=a.b c.d\nfailed-private=1\n"
        )

    def test_real_process(self) -> None:
        """The default runner starts the engine as a process."""
        fake = self.dir / "repo-policy"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "out = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--out='))\n"
            f"open(out, 'w').write({output([result('a.b', 'ok')])!r})\n",
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        env = os.environ | self.env | {"ENGINE": str(fake)}
        process = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(process.returncode, 0, process.stderr)


if __name__ == "__main__":
    unittest.main()
