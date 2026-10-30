"""Require literal builtin destinations and preserve command's query options."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from unittest import mock

from tests.plugin import test_repository_environment as environments
from tests.plugin.shell_helpers import bash_argv, child_environment
from agent_workflow.hooks.handlers import outbound


SETUP = "name=GH_; name=${name}REPO; "
WRITERS = (
    'printf -v "$name" %s second/target; ',
    'printf -v"$name" %s second/target; ',
    'read -r "$name" <<< second/target; ',
    'read -ra "$name" <<< second/target; ',
    'mapfile -t "$name" <<< second/target; ',
    'readarray -t "$name" <<< second/target; ',
    'declare "$name=second/target"; ',
    'typeset "$name=second/target"; ',
    'local "$name=second/target"; ',
    'export "$name=second/target"; ',
    'readonly "$name=second/target"; ',
    'declare -n reference="$name"; reference=second/target; ',
    'typeset -n reference="$name"; reference=second/target; ',
    'local -n reference="$name"; reference=second/target; ',
    'declare -n "$name=reference"; ',
    'typeset -n "$name=reference"; ',
    'export -n "$name"; ',
    'unset "$name"; ',
    'unset -v "$name"; ',
    'read -r -a"$name" <<< second/target; ',
    'mapfile -n "$count" -O "$offset" -t "$name" <<< second/target; ',
)
QUERY_OPTIONS = ("-p -v", "-p -V", "-pv", "-pV", "-vp", "-Vp", "-v -p", "-V -p",
                 "-p -v -p", "-p -V --")


class RepositoryVariableNamesTest(environments.RepositoryFixture):
    def setUp(self):
        super().setUp()
        config = self.work / ".git/config"
        config.write_text(config.read_text(encoding="utf-8").replace("example/other", "example/owned"), encoding="utf-8")
        (self.work / "settings.sh").write_text(":\n", encoding="utf-8")
        self.gh = "gh issue comment 47 --body-file body.md"
        os.environ["GH_REPO"] = "example/owned"

    def assert_unknown(self, command):
        for role in ("executor", "researcher", "manager"):
            with self.subTest(command=command, role=role):
                answer = self.decide(outbound, command, role)
                self.assertIsNotNone(answer)
                self.assertEqual(answer["decision"], "deny")
                self.assertIn("-R", answer["reason"])
                self.assertNotIn("\nАдресат:", answer["reason"])

    def assert_owned(self, command):
        for role in ("executor", "researcher", "manager"):
            with self.subTest(command=command, role=role):
                self.assertIsNone(self.decide(outbound, command, role))

    def test_all_listed_writer_kinds_require_literal_names(self):
        for writer in WRITERS:
            command = SETUP + writer + self.gh
            self.assertNotIn("GH_REPO", command)
            self.assert_unknown(command)

    def test_substitutions_and_wrappers_do_not_prove_a_variable_name(self):
        targets = ('"$name"', '"${name}"', '"$(printf %s%s GH_ REPO)"', '`printf %s%s GH_ REPO`')
        for target in targets:
            for wrapper in ("", "command -p ", "builtin ", "LOCAL=1 command -p builtin "):
                for writer in ("printf -v " + target + " %s second/target; ",
                               "read -r " + target + " <<< second/target; ",
                               "export " + target + "; ", "unset " + target + "; "):
                    self.assert_unknown(SETUP + wrapper + writer + self.gh)

    def test_computed_names_require_an_explicit_repository_without_an_exemption(self):
        with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_OPTION_OWN_REPOS": ""}):
            for writer in WRITERS:
                self.assert_unknown(SETUP + writer + self.gh)

    def test_explicit_repository_makes_a_computed_writer_reviewable(self):
        for writer in WRITERS:
            for repository in ("example/owned", "second/target"):
                for role in ("executor", "researcher", "manager"):
                    with self.subTest(writer=writer, repository=repository, role=role):
                        self.assert_repository(SETUP + writer + self.gh + " -R " + repository,
                                               repository, role, exempt=False)

    def test_independent_safeguard_rejects_computed_names_even_with_an_owned_model_result(self):
        for writer in WRITERS:
            for role in ("executor", "researcher", "manager"):
                with self.subTest(writer=writer, role=role), mock.patch.object(
                        outbound, "scoped_commands", return_value=iter([
                            (self.gh.split(), self.work, "example/owned", True, True)])):
                    answer = self.decide(outbound, SETUP + writer + self.gh, role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")

    def test_literal_names_keep_dynamic_values_and_redirection_data_separate(self):
        for writer in ('printf -v out %s "$value"; ', 'read -r line <<< "$value"; ',
                       'read -p "$prompt" -r line <<< "$value"; ', 'read -ra array <<< "$value"; ',
                       'read -r -aarray <<< "$value"; ', 'mapfile -t array <<< "$value"; ',
                       'readarray -n "$count" -t array <<< "$value"; ',
                       'declare out="$value"; ', 'typeset out="$value"; ', 'local out="$value"; ',
                       'export out="$value"; ', 'readonly out="$value"; ', 'unset out; '):
            self.assert_owned(writer + self.gh)

    def test_read_and_printf_without_a_github_action_do_not_refuse(self):
        for command in ('read -r line', 'printf -v out %s text', 'read -r "$name"',
                        'printf -v "$name" %s text', 'mapfile "$name"', 'declare -n ref="$name"'):
            self.assert_owned(command)

    def test_query_mode_accepts_all_option_orders_and_groupings(self):
        for options in QUERY_OPTIONS:
            for wrapper in ("", "builtin ", "LOCAL=1 builtin "):
                for word in ("source", "eval", "set", "."):
                    command = wrapper + "command " + options + " " + word + " >/dev/null; " + self.gh
                    self.assert_owned(command)
                    self.assertEqual(outbound.repository_safeguard(command, ["example/owned"]), (True, False))
                    rows = [row for row in outbound.scoped_commands(command, self.work) if row[0][0] == "gh"]
                    self.assertEqual(rows[0][2:], ("example/owned", True, True))

    def test_query_options_stop_at_the_operand_or_double_dash(self):
        for prefix in ("command -p true -v source; ", 'command -p -v printf -v "$name"; '):
            self.assert_owned(prefix + self.gh)
        for prefix in ("command -p -- source ./settings.sh; ", "command -- builtin eval ':'; "):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(prefix=prefix, role=role):
                    self.assert_repository(prefix + self.gh + " -R example/owned", "example/owned", role, exempt=False)

    def test_literal_repository_writers_preserve_the_previous_refusal(self):
        for prefix in ("printf -v GH_REPO %s second/target; ", "read -r GH_REPO <<< second/target; ",
                       "mapfile -t GH_REPO <<< second/target; "):
            self.assert_unknown(prefix + self.gh)
        self.assert_owned("export GH_REPO=example/owned; " + self.gh)

    def test_scalar_writers_change_the_real_child_environment(self):
        child = shlex.join([sys.executable, "-B", "-I", "-c",
                            'import json,os; print(json.dumps(os.environ.get("GH_REPO")))'])
        for writer in (WRITERS[0], WRITERS[1], WRITERS[2], WRITERS[6], WRITERS[7], WRITERS[9], WRITERS[10],
                       WRITERS[11], WRITERS[12]):
            self.assert_unknown(SETUP + writer + self.gh)
            with self.subTest(phase="live Bash", writer=writer):
                command = bash_argv(self, minimum=(4, 3) if " -n " in writer else (3, 2))
                result = subprocess.run(command + [SETUP + writer + child], cwd=self.work,
                                        env=child_environment(self.tmp, "example/owned"),
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), "second/target")

    def test_split_query_options_leave_the_actual_child_environment_unchanged(self):
        child = shlex.join([sys.executable, "-B", "-I", "-c",
                            'import json,os; print(json.dumps(os.environ.get("GH_REPO")))'])
        for options in QUERY_OPTIONS:
            prefix = "command " + options + " source >/dev/null; "
            self.assert_owned(prefix + self.gh)
            with self.subTest(phase="live Bash", options=options):
                result = subprocess.run(bash_argv(self) + [prefix + child], cwd=self.work,
                                        env=child_environment(self.tmp, "example/owned"),
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), "example/owned")
