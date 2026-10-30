"""Bind GitHub consent to the environment and directory of each shell scope."""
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


class RepositoryScopeTest(environments.RepositoryFixture):
    def setUp(self):
        super().setUp()
        self.owned = self.work / "owned"
        self.owned.mkdir()
        environments.previous.GuardRoundFourTest.origin(self, self.owned, "example/owned")
        (self.owned / "body.md").write_text("Synthetic child publication.\n", encoding="utf-8")
        self.gh = "gh issue comment 47 --body-file body.md"

    def assert_child(self, command, inherited, expected_value, expected_cwd=None, exempt=True):
        observer = shlex.join([sys.executable, "-B", "-I", "-c",
                               'import json, os; print(json.dumps([os.environ.get("GH_REPO"), os.getcwd()]))'])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GH_REPO", None)
            if inherited is not None:
                os.environ["GH_REPO"] = inherited
            repository = expected_value or ("example/owned" if expected_cwd == self.owned else "example/other")
            for role in ("executor", "researcher", "manager"):
                with self.subTest(command=command, inherited=inherited, role=role):
                    self.assert_repository(command, repository, role, exempt=exempt)
        with self.subTest(phase="live Bash", command=command):
            process = subprocess.run(bash_argv(self) + [command.replace("gh ", observer + " ")],
                                     cwd=self.work, env=child_environment(self.tmp, inherited),
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(process.stderr, "")
            actual = json.loads(process.stdout)
            self.assertEqual(actual, [expected_value, str(expected_cwd or self.work)])

    def test_subshell_export_does_not_change_its_parent(self):
        self.assert_child("(export GH_REPO=example/owned); " + self.gh, "example/other", "example/other")

    def test_nested_subshell_export_does_not_change_its_parent(self):
        self.assert_child("( ( export GH_REPO=example/owned ); ); " + self.gh, "example/other", "example/other")

    def test_subshell_assignment_does_not_change_its_parent(self):
        self.assert_child("(GH_REPO=example/owned); " + self.gh, "example/other", "example/other")

    def test_subshell_unset_does_not_change_its_parent(self):
        self.assert_child("(unset GH_REPO); " + self.gh, "example/owned", "example/owned")

    def test_brace_groups_share_environment_and_directory(self):
        cases = (("{ export GH_REPO=example/owned; }; ", "example/other", "example/owned", None),
                 ("{ unset GH_REPO; }; ", "example/owned", None, None),
                 ("{ GH_REPO=example/owned; }; ", "example/other", "example/owned", None),
                 ("{ { export GH_REPO=example/owned; }; }; ", "example/other", "example/owned", None),
                 ("{ cd owned; }; ", None, None, self.owned))
        for prefix, inherited, value, cwd in cases:
            with self.subTest(prefix=prefix):
                self.assert_child(prefix + self.gh, inherited, value, cwd, exempt=inherited != "example/other")

    def test_pipeline_parts_have_separate_environment_and_directory(self):
        for prefix in ("export GH_REPO=example/owned | :; ", ": | export GH_REPO=example/owned; ",
                       ": | { export GH_REPO=example/owned; }; ",
                       "{ export GH_REPO=example/owned; } | :; "):
            self.assert_child(prefix + self.gh, "example/other", "example/other")
        self.assert_child("export GH_REPO=example/owned | " + self.gh, "example/other", "example/other")
        self.assert_child("cd owned | " + self.gh, None, None)
        self.assert_child(": | { cd owned; }; " + self.gh, None, None)
        self.assert_child("unset GH_REPO | :; " + self.gh, "example/owned", "example/owned")

    def test_command_substitution_does_not_change_its_parent(self):
        for prefix in ("$(export GH_REPO=example/owned); ", "discard=$(export GH_REPO=example/owned); ",
                       'discard="$(export GH_REPO=example/owned)"; ',
                       "discard=$( ( export GH_REPO=example/owned ); ); ",
                       'discard="$(discard=$(export GH_REPO=example/owned))"; ',
                       "`export GH_REPO=example/owned`; "):
            self.assert_child(prefix + self.gh, "example/other", "example/other")
        self.assert_child("$(unset GH_REPO); " + self.gh, "example/owned", "example/owned")
        self.assert_child("discard=$(cd owned); " + self.gh, None, None)

    def test_subshell_directory_is_restored_for_the_next_command(self):
        self.assert_child("(cd owned); " + self.gh, None, None)
        self.assert_child("( ( cd owned ); ); " + self.gh, None, None)
        self.assert_child("{ (cd owned); }; " + self.gh, None, None)

    def test_commands_inside_scopes_use_their_local_environment_and_body_path(self):
        qowned = shlex.quote(str(self.owned))
        cases = (("(cd " + qowned + "; " + self.gh + "); unset GH_REPO; " + self.gh, [("example/other", self.work)]),
                 ("(unset GH_REPO; " + self.gh + "); " + self.gh, [("example/other", self.work)]),
                 ("(export GH_REPO=example/other; " + self.gh + "); " + self.gh,
                  [("example/other", self.work), ("example/owned", self.work)]),
                 ("(cd owned; export GH_REPO=example/other; " + self.gh + "); " + self.gh,
                  [("example/other", self.owned), ("example/owned", self.work)]),
                 (": | { cd " + qowned + "; unset GH_REPO; " + self.gh + "; }; " + self.gh, []),
                 ("discard=$(unset GH_REPO; " + self.gh + "); " + self.gh, [("example/other", self.work)]),
                 ("discard=`unset GH_REPO; " + self.gh + "`; " + self.gh, [("example/other", self.work)]))
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            for command, directories in cases:
                with self.subTest(command=command):
                    actions = outbound.find(command, self.work, ["example/owned"])
                    self.assertEqual([action[1] for action in actions], [repo for repo, _ in directories])
                    self.assertEqual([body for action in actions for body in action[3]],
                                     ["Текст із файла " + str(path / "body.md") + ":\n" +
                                      (path / "body.md").read_text(encoding="utf-8")
                                      for _, path in directories])

    def test_export_attributes_and_shell_variables_are_copied(self):
        for prefix, exempt in (("(export -n GH_REPO); ", True), ("(unset GH_REPO; GH_REPO=example/other); ", False),
                               ("(source ./unknown.sh); ", False)):
            with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
                for role in ("executor", "researcher", "manager"):
                    self.assert_repository(prefix + self.gh, "example/owned", role, exempt=exempt)
        self.assert_child("TARGET=example/other; (TARGET=example/owned); export GH_REPO=$TARGET; " + self.gh,
                          None, "example/other")
        self.assert_child("export GH_REPO=example/owned; (unset GH_REPO); " + self.gh,
                          "example/other", "example/owned", exempt=False)
        for role in ("executor", "researcher", "manager"):
            self.assert_repository("(eval 'export GH_REPO=example/other'); " + self.gh, None, role)

    def test_quoted_punctuation_and_literal_braces_are_arguments(self):
        for argument in ("--title '('", "--title ')'", "--title '{'", "--title '}'", "--title '|'",
                         "--title '{literal}'"):
            self.assert_child(self.gh + " " + argument, "example/other", "example/other")
        for role in ("executor", "researcher", "manager"):
            self.assert_repository(self.gh + " --title '$(export GH_REPO=example/owned)'", None, role)

    def test_unknown_scope_never_grants_an_owned_repository_exemption(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            unknown = ("(export GH_REPO=example/owned; " + self.gh,
                       "{ export GH_REPO=example/owned; " + self.gh,
                       ") ; " + self.gh, "f() { export GH_REPO=example/owned; }; " + self.gh,
                       "((GH_REPO=1)); " + self.gh, "discard=$((GH_REPO=1)); " + self.gh,
                       "if true; then unset GH_REPO; fi; " + self.gh,
                       "shopt -s lastpipe; : | unset GH_REPO; " + self.gh)
            for command in unknown + tuple(command + " --repo example/owned" for command in unknown):
                for role in ("executor", "researcher", "manager"):
                    with self.subTest(command=command, role=role):
                        self.assert_repository(command, None, role)
