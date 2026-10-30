"""Compare repository consent with child environments and Git's default clone paths."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.shell_helpers import bash_argv, child_environment
from tests.plugin.test_boundaries import bash
from tests.plugin import test_guard_round4 as previous
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import outbound, write_scope


class RepositoryFixture(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self._saved["GH_REPO"] = os.environ.pop("GH_REPO", None)
        self.topic = self.make_topic(task="task-a")
        self.work = self.topic / "work/task-a"
        self.work.mkdir(parents=True)
        previous.GuardRoundFourTest.origin(self, self.work, "example/other")
        (self.work / "body.md").write_text("Synthetic publication.\n", encoding="utf-8")
        os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = "example/owned"

    def decide(self, handler, command, role, cwd=None):
        self.set_role(role, self.topic, "task-a")
        return handler.handle(bash(command, cwd or self.work), coordinator.Context({}))

    def assert_repository(self, command, repository, role, exempt=True):
        answer = self.decide(outbound, command, role)
        if repository == "example/owned" and exempt:
            self.assertIsNone(answer)
        else:
            self.assertIsNotNone(answer)
            self.assertEqual(answer["decision"], "deny" if repository is None or role != "manager" else "ask")
            if repository and role == "manager":
                self.assertIn("\nАдресат: " + repository + "\n", answer["reason"])
                self.assertIn("Synthetic publication.", answer["reason"])


class ShellRepositoryTest(RepositoryFixture):
    def test_child_environment_determines_the_effective_repository(self):
        cases = (
            ("", None, None),
            ("GH_REPO=example/owned; ", None, None),
            ("GH_REPO=example/other; ", None, None),
            ("GH_REPO=example/owned\n", None, None),
            ("GH_REPO=example/owned; ", "example/other", "example/owned"),
            ("GH_REPO=example/other; ", "example/owned", "example/other"),
            ("GH_REPO=example/owned ", None, "example/owned"),
            ("export GH_REPO=example/owned; ", None, "example/owned"),
            ("GH_REPO=example/owned; export GH_REPO; ", None, "example/owned"),
            ("export GH_REPO; ", "example/owned", "example/owned"),
            ("export -n GH_REPO; ", "example/owned", None),
            ("unset GH_REPO; ", "example/owned", None),
            ("unset -v GH_REPO; ", "example/owned", None),
            ("env GH_REPO=example/owned ", None, "example/owned"),
            ("env -u GH_REPO ", "example/owned", None),
            ("env -uGH_REPO ", "example/owned", None),
            ("env --unset=GH_REPO ", "example/owned", None),
            ("env -i ", "example/owned", None),
            ("GH_REPO=example/owned env -u GH_REPO ", None, None),
            ("env -u GH_REPO GH_REPO=example/owned ", None, "example/owned"),
            ("command env -- GH_REPO=example/owned ", None, "example/owned"),
            ("GH_REPO=example/other env GH_REPO=$GH_REPO ", "example/owned", "example/owned"),
            ("export GH_REPO=; ", "example/owned", ""),
            ("REPOSITORY=example/owned; GH_REPO=$REPOSITORY ", None, "example/owned"),
        )
        observer = shlex.join([sys.executable, "-B", "-I", "-c",
                               'import json, os; print(json.dumps(os.environ.get("GH_REPO")))'])
        consent_required = {("GH_REPO=example/owned; ", "example/other"),
                            ("GH_REPO=example/other env GH_REPO=$GH_REPO ", "example/owned"),
                            ("REPOSITORY=example/owned; GH_REPO=$REPOSITORY ", None)}
        for prefix, inherited, expected in cases:
            for role in ("executor", "researcher", "manager"):
                with self.subTest(prefix=prefix, inherited=inherited, role=role), mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("GH_REPO", None)
                    if inherited is not None:
                        os.environ["GH_REPO"] = inherited
                    self.assert_repository(prefix + "gh issue comment 1 --body-file body.md",
                                           expected or "example/other", role, exempt=(prefix, inherited) not in consent_required)
            with self.subTest(phase="live Bash", prefix=prefix, inherited=inherited):
                process = subprocess.run(bash_argv(self) + [prefix + observer],
                                         env=child_environment(self.tmp, inherited), cwd=self.work,
                                         capture_output=True, text=True, timeout=10)
                if prefix == "env --unset=GH_REPO " and process.returncode:
                    self.assertRegex(process.stderr, r"env:.*(?:unsetenv nset=GH_REPO|illegal option|unrecognized option)")
                    self.assertEqual(process.stdout, "")
                else:
                    self.assertEqual(process.returncode, 0, process.stderr)
                    self.assertEqual(json.loads(process.stdout), expected)

    def test_foreign_unexported_assignment_requires_consent_at_an_owned_origin(self):
        with mock.patch.object(outbound, "repo_of", return_value="example/owned"):
            for role in ("executor", "researcher", "manager"):
                self.assert_repository("GH_REPO=example/other; gh issue comment 1 --body-file body.md",
                                       "example/owned", role, exempt=False)

    def test_prefix_assignment_does_not_change_expansion_of_command_arguments(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/other"}):
            for role in ("executor", "researcher", "manager"):
                self.assert_repository('GH_REPO=example/owned gh issue comment 1 --repo "$GH_REPO" --body-file body.md',
                                       "example/other", role)

    def test_unknown_shell_environment_never_grants_an_owned_repository_exemption(self):
        prefixes = ("source ./settings.sh; ", ". ./settings.sh; ", "eval 'GH_REPO=example/other'; ",
                    "source ./settings.sh; GH_REPO=example/owned; ",
                    "export GH_REPO=$UNRESOLVED_REPOSITORY; ",
                    "GH_REPO=$(printf example/other); ", 'GH_REPO="$(printf example/other)" ',
                    "GH_REPO=$UNRESOLVED_REPOSITORY ")
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            for prefix in prefixes:
                for role in ("executor", "researcher", "manager"):
                    with self.subTest(prefix=prefix, role=role):
                        self.assert_repository(prefix + "gh issue comment 1 --body-file body.md", None, role)

    def test_known_recipient_after_unknown_shell_code_still_requires_consent(self):
        for prefix in ("source ./settings.sh; gh issue comment 1 --repo example/owned",
                       "source ./settings.sh; export GH_REPO=example/owned; gh issue comment 1",
                       "source ./settings.sh; GH_REPO=example/owned gh issue comment 1",
                       "source ./settings.sh; env GH_REPO=example/owned gh issue comment 1"):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(prefix=prefix, role=role):
                    self.assert_repository(prefix + " --body-file body.md", "example/owned", role, exempt=False)

    def test_unset_after_unknown_shell_code_restores_the_origin(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            for role in ("executor", "researcher", "manager"):
                self.assert_repository("source ./settings.sh; cd " + shlex.quote(str(self.work)) +
                                       "; unset GH_REPO; gh issue comment 1 --body-file body.md",
                                       "example/other", role)

    def test_export_and_unset_do_not_restore_unknown_values_or_working_directories(self):
        with mock.patch.object(outbound, "repo_of", return_value="example/owned"):
            for prefix in ("source ./settings.sh; export GH_REPO; ", "source ./settings.sh; unset GH_REPO; "):
                for role in ("executor", "researcher", "manager"):
                    with self.subTest(prefix=prefix, role=role):
                        self.assert_repository(prefix + "gh issue comment 1 --body-file body.md", None, role)


class DefaultCloneDirectoryTest(RepositoryFixture):
    def setUp(self):
        super().setUp()
        self.source = self.topic / "reference"
        self.source.mkdir()
        previous.GuardRoundFourTest.origin(self, self.source)
        self.protected = self.tmp / "protected"
        self.protected.mkdir()
        self.manager = self.topic / "manager"
        self.manager.mkdir()
        (self.work / "source-file.bundle").write_text("Synthetic file source.\n", encoding="utf-8")

    def assert_clone(self, command, role, cwd, expected):
        with mock.patch.object(write_scope.paths, "temp_roots", return_value=[]):
            answer = self.decide(write_scope, command, role, cwd)
        self.assertEqual(answer["decision"] if answer else "pass", expected)

    def test_dot_git_source_uses_the_parent_name_and_checks_symlink_destination(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            link = cwd / "reference"
            if not link.is_symlink():
                link.symlink_to(self.protected, target_is_directory=True)
            for source in (str(self.source / ".git"), "host.invalid:reference/.git", str(self.source / ".git") + "/"):
                for option in ("--depth 1", "--depth=1"):
                    with self.subTest(role=role, source=source, option=option):
                        self.assert_clone("git clone " + option + " " + shlex.quote(source), role, cwd,
                                          "ask" if role == "manager" else "deny")

    def test_bare_and_mirror_default_names_have_a_git_suffix(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            link = cwd / "reference.git"
            if not link.is_symlink():
                link.symlink_to(self.protected, target_is_directory=True)
            for option in ("--bare", "--mirror", "--naked", "--mirror --no-bare", "--bare --no-bare --mirror"):
                with self.subTest(role=role, option=option):
                    self.assert_clone("git clone " + option + " " + shlex.quote(str(self.source)), role, cwd,
                                      "ask" if role == "manager" else "deny")

    def test_explicit_destinations_override_default_names(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            for option in ("--depth 1", "--bare", "--mirror"):
                with self.subTest(role=role, option=option):
                    self.assert_clone("git clone " + option + " " + shlex.quote(str(self.source / ".git")) + " local-copy",
                                      role, cwd, "pass")
            self.assert_clone("git clone " + shlex.quote(str(self.work / "source-file.bundle")) + " local-copy",
                              role, cwd, "pass")

    def test_ordinary_default_destinations_and_clone_option_values_pass(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            for option in ("--depth 1", "--depth=1", "--origin upstream", "--reference " + shlex.quote(str(self.source)),
                           "--config synthetic.flag=value", "-q -j2", "-qj2", "-qj 2", "--depth 1 --"):
                with self.subTest(role=role, option=option):
                    self.assert_clone("git clone " + option + " " + shlex.quote(str(self.source)), role, cwd, "pass")

    def test_unknown_default_or_explicit_clone_destination_is_refused(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            for tail in ("$UNRESOLVED_REPOSITORY", '"$(printf source)"', "/",
                         "host.invalid:.git", "https://example.invalid/source.git $UNRESOLVED_DESTINATION",
                         "--unrecognized-clone-option source.git", str(self.work / "source-file.bundle"),
                         str(self.work / "source-file")):
                with self.subTest(role=role, tail=tail):
                    command = "git clone " + (shlex.quote(tail) if tail.startswith(str(self.work)) else tail)
                    self.assert_clone(command, role, cwd, "deny")

    def test_default_name_normalization_matches_git_before_symlink_checks(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            for name, source in (("reference", "user@host.invalid:reference.git"),
                                 ("reference", "ssh://user@host.invalid:2222/path/reference.git/"),
                                 ("reference", "host.invalid:path/reference/.git"),
                                 ("two words", "/path/two  words.git "),
                                 ("2222", "/path/reference:2222.git")):
                link = cwd / name
                if not link.is_symlink():
                    link.symlink_to(self.protected, target_is_directory=True)
                with self.subTest(role=role, source=source):
                    self.assert_clone("git clone " + shlex.quote(source), role, cwd,
                                      "ask" if role == "manager" else "deny")
