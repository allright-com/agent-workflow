"""Check declaration environments and an independent bound on repository exemptions."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from unittest import mock

from tests.plugin import test_repository_environment as environments
from tests.plugin.shell_helpers import bash_argv, bash_version, child_environment
from agent_workflow.hooks.handlers import outbound


class RepositoryExemptionTest(environments.RepositoryFixture):
    def setUp(self):
        super().setUp()
        config = self.work / ".git/config"
        config.write_text(config.read_text(encoding="utf-8").replace("example/other", "example/owned"), encoding="utf-8")
        (self.work / "settings.sh").write_text(":\n", encoding="utf-8")
        self.gh = "gh issue comment 1 --body-file body.md"

    def assert_decisions(self, command, repository, exempt=False):
        for role in ("executor", "researcher", "manager"):
            with self.subTest(command=command, role=role):
                answer = self.decide(outbound, command, role)
                if exempt:
                    self.assertIsNone(answer)
                else:
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "ask" if repository and role == "manager" else "deny")
                    if repository and role == "manager":
                        self.assertIn("\nАдресат: " + repository + "\n", answer["reason"])
                        self.assertIn(command, answer["reason"])
                        self.assertIn("Synthetic publication.", answer["reason"])

    def assert_child(self, prefix, inherited, effective):
        observer = shlex.join([sys.executable, "-B", "-I", "-c",
                               'import json, os; print(json.dumps(os.environ.get("GH_REPO")))'])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_REPO", None)
            if inherited is not None:
                os.environ["GH_REPO"] = inherited
            commands = [row for row in outbound.scoped_commands(prefix + self.gh, self.work) if row[0][0] == "gh"]
            self.assertEqual(len(commands), 1)
            self.assertEqual(commands[0][2], effective or "")
            self.assert_decisions(prefix + self.gh, effective or "example/owned")
        with self.subTest(phase="live Bash", prefix=prefix, inherited=inherited):
            command = bash_argv(self, minimum=(4, 2) if "declare -g" in prefix else (3, 2))
            process = subprocess.run(command + [prefix + observer], cwd=self.work,
                                     env=child_environment(self.tmp, inherited),
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr)
            if bash_version(command[0]) < (4, 0) and prefix in {
                    "GH_REPO=example/other readonly GH_REPO; ",
                    "GH_REPO=example/other declare -r GH_REPO; ",
                    "GH_REPO=example/other declare -rx GH_REPO; "}:
                self.assertRegex(process.stderr, r"^[^\n]+: GH_REPO: readonly variable\n$")
            else:
                self.assertEqual(process.stderr, "")
            self.assertEqual(json.loads(process.stdout), effective)

    def test_prefix_export_matches_the_actual_child_environment(self):
        for inherited in (None, "example/owned"):
            with self.subTest(inherited=inherited):
                self.assert_child("GH_REPO=example/other export GH_REPO; ", inherited, "example/other")

    def test_export_arguments_expand_before_the_prefix_environment_is_applied(self):
        for inherited, effective in ((None, ""), ("example/owned", "example/owned")):
            with self.subTest(inherited=inherited):
                self.assert_child("GH_REPO=example/other export GH_REPO=$GH_REPO; ", inherited, effective)

    def test_declaration_options_preserve_only_the_values_bash_preserves(self):
        cases = (("GH_REPO=example/other command export GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other builtin export GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other readonly GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other declare -x GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other typeset -x GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other declare -r GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other declare -rx GH_REPO; ", "example/other"),
                 ("GH_REPO=example/other export GH_REPO=example/owned; ", "example/owned"),
                 ("GH_REPO=example/other declare -gx GH_REPO=example/third; ", "example/third"),
                 ("export GH_REPO=example/other; ", "example/other"),
                 ("declare -gx GH_REPO=example/other; ", "example/other"))
        for prefix, value in cases:
            for inherited in (None, "example/owned"):
                with self.subTest(prefix=prefix, inherited=inherited):
                    self.assert_child(prefix, inherited, value)

    def test_unrelated_declarations_and_external_commands_keep_the_parent(self):
        for prefix in ("GH_REPO=example/other export TARGET; ", "GH_REPO=example/other export -n GH_REPO; ",
                       "GH_REPO=example/other declare -gx GH_REPO; ", "GH_REPO=example/other declare GH_REPO; ",
                       "GH_REPO=example/other declare +x GH_REPO; ", "GH_REPO=example/other unset GH_REPO; ",
                       "GH_REPO=example/other command true; "):
            for inherited in (None, "example/owned"):
                with self.subTest(prefix=prefix, inherited=inherited):
                    self.assert_child(prefix, inherited, inherited)

    def test_allexport_controls_match_the_actual_child(self):
        for prefix in ("set -a; GH_REPO=example/other; ", "set -o allexport; GH_REPO=example/other; ",
                       "set -a; declare GH_REPO=example/other; ", "set -a; readonly GH_REPO=example/other; "):
            self.assert_child(prefix, None, "example/other")

    def test_every_visible_foreign_value_disables_the_owned_exemption(self):
        for command in ("GH_REPO=example/other; " + self.gh,
                        "GH_REPO=example/other true; " + self.gh,
                        "(GH_REPO=example/other); " + self.gh,
                        "env GH_REPO=example/other true; " + self.gh,
                        "GH_REPO=example/other " + self.gh + " --repo example/owned",
                        self.gh + "; GH_REPO=example/other"):
            self.assert_decisions(command, "example/owned")
        self.assert_decisions("printf '%s' 'GH_REPO=example/other' >/dev/null; " + self.gh, None)
        with mock.patch.dict(os.environ, {"GH_REPO": "example/other"}):
            self.assert_decisions("GH_REPO=example/owned " + self.gh, "example/owned")
            self.assert_decisions("env -u GH_REPO " + self.gh, "example/owned")

    def test_nonliteral_values_and_unknown_shell_code_disable_the_exemption(self):
        for prefix in ("TARGET=example/owned; GH_REPO=$TARGET ", "GH_REPO=$(printf example/owned) ",
                       "source ./settings.sh; ", ". ./settings.sh; ", "eval ':'; ",
                       "set -a; ", "set -o allexport; ", "GH_REPO=; "):
            self.assert_decisions(prefix + self.gh + " --repo example/owned", "example/owned")

    def test_all_literal_values_must_be_owned_even_when_the_model_is_wrong(self):
        argv = self.gh.split()
        for command in ("GH_REPO=example/other export GH_REPO; " + self.gh,
                        "set -a; GH_REPO=example/other; " + self.gh,
                        "function choose { GH_REPO=example/other; }; choose; " + self.gh,
                        "declare -gx GH_REPO=example/other; " + self.gh):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(command=command, role=role), mock.patch.object(
                        outbound, "scoped_commands", return_value=iter([(argv, self.work, "example/owned", True, True)])):
                    answer = self.decide(outbound, command, role)
                    self.assertIsNotNone(answer)
                    known = not command.startswith("function ")
                    self.assertEqual(answer["decision"], "ask" if role == "manager" and known else "deny")
                    if role == "manager" and known:
                        self.assertIn("\nАдресат: example/owned\n", answer["reason"])

    def test_only_owned_literal_candidates_keep_the_exemption(self):
        for prefix in ("", "GH_REPO=example/owned; ", "export GH_REPO=example/owned; ",
                       "GH_REPO=example/owned export GH_REPO; ", "readonly GH_REPO=example/owned; ",
                       "declare -gx GH_REPO=example/owned; ", "env GH_REPO=github.com/Example/Owned ",
                       "(export GH_REPO=example/owned); ", "{ export GH_REPO=example/owned; }; "):
            for inherited in (None, "example/owned"):
                with self.subTest(prefix=prefix, inherited=inherited), mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GH_REPO", None)
                    if inherited is not None:
                        os.environ["GH_REPO"] = inherited
                    self.assert_decisions(prefix + self.gh, "example/owned", exempt=True)
