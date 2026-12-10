"""The GitHub Actions workflow passes every secret the package reads, and nothing else,
and carries job history and AI fit notes from one run to the next."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

from usajobs_monitor.config import DEFAULT_AI_KEY_ENV, DELIVERY_SECRET_ENV, OPENAI_KNOWN_HOSTS
from usajobs_monitor.delivery import EMAIL_ENV
from usajobs_monitor.fit import FIT_CACHE_NAME
from usajobs_monitor.tracking import HISTORY_NAME

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "usajobs-monitor.yml"
HAS_SHELL = os.name == "posix" and shutil.which("bash") is not None


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.steps = self.text.split("\n      - ")

    def step(self, name):
        for chunk in self.steps:
            if chunk.startswith(f"name: {name}\n"):
                return chunk
        self.fail(f"no step named {name!r}")

    def script(self, name):
        """The ``run: |`` block of a step, as the shell gets it."""
        lines = self.step(name).splitlines()
        body = []
        for line in lines[lines.index("        run: |") + 1:]:
            if line.strip() and not line.startswith(" " * 10):
                break
            body.append(line)
        return textwrap.dedent("\n".join(body)) + "\n"

    def run_script(self, name, folder, **env):
        # The options GitHub uses for a bash step.
        return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.script(name)],
                              cwd=folder, env={"PATH": os.environ.get("PATH", ""), **env},
                              capture_output=True, text=True, timeout=30)

    def test_secrets_match_the_package(self):
        expected = {"USAJOBS_EMAIL", "USAJOBS_API_KEY", *EMAIL_ENV.values()}
        for names in DELIVERY_SECRET_ENV.values():
            expected.update(names.values())
        # The default key variables of the two API providers, so ai.api_key_env can stay unset.
        expected.update({DEFAULT_AI_KEY_ENV, *OPENAI_KNOWN_HOSTS.values()})
        passed = set(re.findall(r"^\s+(\w+): \$\{\{ secrets\.(\w+) \}\}$", self.text, re.M))
        self.assertEqual({env for env, _ in passed}, expected)
        self.assertTrue(all(env == secret for env, secret in passed), "env names must equal secret names")

    def test_secrets_reach_only_the_run_step(self):
        with_secrets = [step.splitlines()[0] for step in self.steps if "secrets." in step]
        self.assertEqual(with_secrets, ["name: Search and deliver"])

    def test_refuses_public_repositories(self):
        self.assertIn("if: github.event.repository.private", self.text)

    def test_checkout_does_not_keep_the_token(self):
        checkout = [step for step in self.steps if step.startswith("uses: actions/checkout@")]
        self.assertEqual(len(checkout), 1)
        self.assertIn("\n        with:\n          persist-credentials: false\n", checkout[0])

    def test_extras_reach_the_shell_only_as_an_environment_variable(self):
        # Pasted into the script, a variable's value would run as shell code.
        uses = re.findall(r"^.*\bvars\.USAJOBS_EXTRAS\b.*$", self.text, re.M)
        self.assertEqual([line.strip() for line in uses], ["EXTRAS: ${{ vars.USAJOBS_EXTRAS }}"])
        self.assertIn("EXTRAS: ${{ vars.USAJOBS_EXTRAS }}", self.step("Install usajobs-monitor"))

    def test_history_and_fit_notes_use_the_package_file_names(self):
        for name in ("Put history and fit notes in the reports folder",
                     "Keep job history and fit notes for the next run"):
            script = self.script(name)
            self.assertIn(HISTORY_NAME, script)
            self.assertIn(FIT_CACHE_NAME, script)

    @unittest.skipUnless(HAS_SHELL, "needs bash")
    def test_install_adds_the_extras_from_the_variable(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "bin").mkdir()
            pip = folder / "bin" / "pip"
            pip.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$PIP_ARGS"\n', encoding="utf-8")
            pip.chmod(0o755)
            path = f"{folder / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
            for extras, expected in (("", "install\n.\n"), ("ai", "install\n.[ai]\n"),
                                     (" ai, mcp \n", "install\n.[ai,mcp]\n")):
                with self.subTest(extras=extras):
                    args = folder / "args.txt"
                    done = self.run_script("Install usajobs-monitor", folder, PATH=path, EXTRAS=extras,
                                           PIP_ARGS=str(args))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(args.read_text(encoding="utf-8"), expected)
                    args.unlink()
            for extras in ("ai;touch hacked", "ai]", "$(id)", "../other"):
                with self.subTest(extras=extras):
                    done = self.run_script("Install usajobs-monitor", folder, PATH=path, EXTRAS=extras,
                                           PIP_ARGS=str(folder / "args.txt"))
                    self.assertEqual(done.returncode, 1)
                    self.assertIn("::error::USAJOBS_EXTRAS", done.stdout)
                    self.assertFalse((folder / "args.txt").exists())
                    self.assertFalse((folder / "hacked").exists())

    @unittest.skipUnless(HAS_SHELL, "needs bash")
    def test_history_and_fit_notes_carry_over_between_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            state, reports, output = folder / ".usajobs-state", folder / "search" / "reports", folder / "output"
            env = {"STATE_DIR": ".usajobs-state", "REPORTS": "search/reports", "GITHUB_OUTPUT": str(output)}
            state.mkdir()
            (state / HISTORY_NAME).write_text('{"jobs": {}}', encoding="utf-8")
            (state / FIT_CACHE_NAME).write_text('{"entries": {}}', encoding="utf-8")

            done = self.run_script("Put history and fit notes in the reports folder", folder, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((reports / HISTORY_NAME).read_text(encoding="utf-8"), '{"jobs": {}}')
            self.assertEqual((reports / FIT_CACHE_NAME).read_text(encoding="utf-8"), '{"entries": {}}')
            self.assertIn("Restored job history", done.stdout)
            self.assertIn("Restored AI fit notes", done.stdout)

            # The run rewrites both; the next run must get the new copies.
            shutil.rmtree(state)
            (reports / HISTORY_NAME).write_text('{"jobs": {"1": {}}}', encoding="utf-8")
            (reports / FIT_CACHE_NAME).write_text('{"entries": {"k": {}}}', encoding="utf-8")
            done = self.run_script("Keep job history and fit notes for the next run", folder, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual((state / HISTORY_NAME).read_text(encoding="utf-8"), '{"jobs": {"1": {}}}')
            self.assertEqual((state / FIT_CACHE_NAME).read_text(encoding="utf-8"), '{"entries": {"k": {}}}')
            self.assertEqual(output.read_text(encoding="utf-8"), "found=true\n")

    @unittest.skipUnless(HAS_SHELL, "needs bash")
    def test_runs_without_fit_notes_or_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            output = folder / "output"
            env = {"STATE_DIR": ".usajobs-state", "REPORTS": "reports", "GITHUB_OUTPUT": str(output)}

            done = self.run_script("Put history and fit notes in the reports folder", folder, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("No earlier job history", done.stdout)
            self.assertNotIn("fit notes", done.stdout)

            # AI off: only the history is kept, and the cache is still saved.
            (folder / "reports" / HISTORY_NAME).write_text("{}", encoding="utf-8")
            done = self.run_script("Keep job history and fit notes for the next run", folder, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(sorted(p.name for p in (folder / ".usajobs-state").iterdir()), [HISTORY_NAME])
            self.assertEqual(output.read_text(encoding="utf-8"), "found=true\n")

            # A run that failed before writing anything saves no cache.
            shutil.rmtree(folder / ".usajobs-state")
            (folder / "reports" / HISTORY_NAME).unlink()
            output.unlink()
            done = self.run_script("Keep job history and fit notes for the next run", folder, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse((folder / ".usajobs-state").exists())
            self.assertEqual(output.read_text(encoding="utf-8"), "found=false\n")


if __name__ == "__main__":
    unittest.main()
