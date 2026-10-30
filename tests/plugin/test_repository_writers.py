"""Refuse unmodeled repository writers and distinguish commands from inert words."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from unittest import mock

from tests.plugin import test_repository_environment as environments
from agent_workflow.hooks.handlers import outbound


class RepositoryWritersTest(environments.RepositoryFixture):
    def setUp(self):
        super().setUp()
        config = self.work / ".git/config"
        config.write_text(config.read_text(encoding="utf-8").replace("example/other", "example/owned"), encoding="utf-8")
        for name in ("source", "eval", "set", "settings.sh"):
            (self.work / name).write_text("Synthetic publication.\n" if name != "settings.sh" else ":\n", encoding="utf-8")
        self.gh = "gh issue comment 47 --body-file body.md"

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

    def observe(self, prefix, inherited, expected):
        child = shlex.join([sys.executable, "-B", "-I", "-c",
                            'import json,os; print(json.dumps(os.environ.get("GH_REPO")))'])
        environment = {"PATH": "/usr/bin:/bin", "HOME": str(self.tmp)}
        if inherited is not None:
            environment["GH_REPO"] = inherited
        process = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", prefix + child],
                                 env=environment, cwd=self.work, text=True, capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stderr, "")
        self.assertEqual(json.loads(process.stdout), expected)

    def test_printf_and_read_never_reuse_the_inherited_or_origin_repository(self):
        for prefix in ("printf -v GH_REPO '%s' example/other; ",
                       "builtin printf -v GH_REPO '%s' example/other; ",
                       "command printf -v GH_REPO '%s' example/other; ",
                       "LOCAL=1 command -p builtin printf -v GH_REPO '%s' example/other; ",
                       "read -r GH_REPO <<< example/other; "):
            for inherited in (None, "example/owned"):
                for export in ("", "export GH_REPO; "):
                    with self.subTest(prefix=prefix, inherited=inherited, export=export):
                        self.observe(prefix + export, inherited, "example/other" if inherited or export else None)
                        with mock.patch.dict(os.environ, {}, clear=False):
                            os.environ.pop("GH_REPO", None)
                            if inherited is not None:
                                os.environ["GH_REPO"] = inherited
                            self.assert_unknown(prefix + export + self.gh)

    def test_unknown_writers_are_refused_without_an_owned_exemption_too(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned", "CLAUDE_PLUGIN_OPTION_OWN_REPOS": ""}):
            for prefix in ("printf -v GH_REPO %s example/other; ", "read -r GH_REPO <<< example/other; "):
                self.assert_unknown(prefix + self.gh)

    def test_mapfile_and_name_references_do_not_keep_a_previous_repository(self):
        for prefix in ("mapfile -t GH_REPO <<< example/other; ",
                       "read -ra GH_REPO <<< example/other; ",
                       "declare -n TARGET=GH_REPO; TARGET=example/other; ",
                       "typeset -n TARGET=GH_REPO; TARGET=example/other; ",
                       "declare -n GH_REPO=TARGET; ",
                       "eval 'printf -v GH_REPO %s example/other'; ",
                       "printf '%s' 'GH_REPO=example/other' >/dev/null; "):
            with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
                self.assert_unknown(prefix + self.gh)

    def test_any_unmodeled_mention_disables_the_exemption_independently_of_the_model(self):
        for prefix in ("printf -v GH_REPO %s example/other; ",
                       "read -r GH_REPO <<< example/other; ",
                       "mapfile GH_REPO <<< example/other; ",
                       "declare -n TARGET=GH_REPO; "):
            with mock.patch.object(outbound, "scoped_commands", return_value=iter([
                    (self.gh.split(), self.work, "example/owned", True, True)])):
                answer = self.decide(outbound, prefix + self.gh, "manager")
                self.assertIsNotNone(answer)
                self.assertEqual(answer["decision"], "deny")
                self.assertIn("-R", answer["reason"])

    def test_explicit_repository_restores_a_reviewable_recipient_after_unknown_writers(self):
        for prefix in ("printf -v GH_REPO %s example/other; ", "read -r GH_REPO <<< example/other; ",
                       "mapfile -t GH_REPO <<< example/other; ", "declare -n TARGET=GH_REPO; ",
                       "eval 'export GH_REPO=example/other'; "):
            for repository in ("example/owned", "example/other"):
                for flag in ("-R ", "--repo=", "-R"):
                    for role in ("executor", "researcher", "manager"):
                        with self.subTest(prefix=prefix, repository=repository, flag=flag, role=role):
                            self.assert_repository(prefix + self.gh + " " + flag + repository,
                                                   repository, role, exempt=False)

    def test_unknown_mentions_in_other_scopes_or_after_the_action_still_require_an_explicit_repository(self):
        for command in ("(printf -v GH_REPO %s example/other); " + self.gh,
                        "discard=$(read -r GH_REPO <<< example/other); " + self.gh,
                        self.gh + "; printf -v GH_REPO %s example/other",
                        "printf -v GH_REPO %s example/other; export GH_REPO=example/owned; " + self.gh):
            self.assert_unknown(command)

    def test_inert_words_and_filenames_keep_the_owned_exemption(self):
        for word in ("source", ".", "eval", "set"):
            self.assert_owned("printf '%s' " + shlex.quote(word) + " >/dev/null; " + self.gh)
            self.assert_owned(self.gh + " --title " + shlex.quote(word))
            for query in ("command -v ", "command -V ", "command -pv ", "builtin command -v "):
                self.assert_owned(query + shlex.quote(word) + " >/dev/null; " + self.gh)
        for word in ("source", "eval", "set"):
            self.assert_owned("gh issue comment 47 --body-file " + word)

    def test_disabling_allexport_keeps_the_owned_exemption(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            for command in ("set +a; ", "set +o allexport; ", "command set +a; ",
                            "builtin set +o allexport; ", "LOCAL=1 command -p builtin set +a; "):
                self.assert_owned(command + self.gh)
            for command in ("set -- source eval . set -a; ", "set data -a; ", "set -e; "):
                self.assert_owned(command + self.gh)

    def test_executed_builtins_after_wrappers_and_prefixes_still_remove_the_exemption(self):
        for wrapper in ("", "command ", "builtin ", "LOCAL=1 command -p builtin "):
            for program in ("source ./settings.sh", ". ./settings.sh", "eval ':'", "set -a", "set -o allexport"):
                command = wrapper + program + "; " + self.gh + " -R example/owned"
                for role in ("executor", "researcher", "manager"):
                    with self.subTest(command=command, role=role):
                        self.assert_repository(command, "example/owned", role, exempt=False)

    def test_known_export_unset_and_environment_operands_remain_supported(self):
        for prefix in ("export GH_REPO=example/owned; ", "export GH_REPO; ", "unset GH_REPO; ",
                       "unset -f GH_REPO; ", "export -n GH_REPO; ", "readonly GH_REPO=example/owned; ",
                       "declare -x GH_REPO=example/owned; ", "env -u GH_REPO ",
                       "env --unset=GH_REPO ", "env -uGH_REPO "):
            with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
                self.assert_owned(prefix + self.gh)

    def test_prior_unknown_values_never_fall_back_to_a_stale_repository(self):
        for prefix in ("source ./settings.sh; ", "eval ':'; ", "declare -n GH_REPO=TARGET; export GH_REPO; ",
                       "export GH_REPO=$UNRESOLVED_REPOSITORY; "):
            with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
                self.assert_unknown(prefix + self.gh)

    def test_unparsed_repository_mentions_in_comments_require_an_explicit_repository(self):
        for comment in ("GH_REPO", "GH_REPO=example/owned", "GH_REPO=example/other"):
            self.assert_unknown("# " + comment + "\n" + self.gh)
            self.assert_unknown(self.gh + " # " + comment)
        self.assert_owned("# source eval . set -a\n" + self.gh)
