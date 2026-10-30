"""Keep GitHub repository overrides and clone write destinations aligned with commands."""
from __future__ import annotations

import os
import shlex
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_boundaries import bash
from tests.plugin import test_guard_round4 as previous
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import outbound, write_scope


class RepositoryAndCloneTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self._saved["GH_REPO"] = os.environ.pop("GH_REPO", None)
        self.topic = self.make_topic(task="task-a")
        self.work = self.topic / "work/task-a"
        self.outside = self.topic / "reference"
        self.work.mkdir(parents=True)
        self.outside.mkdir()
        previous.GuardRoundFourTest.origin(self, self.work, "example/owned")
        (self.work / "body.md").write_text("Synthetic publication.\n", encoding="utf-8")
        os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = "example/owned"

    def decide(self, handler, command, role="executor"):
        self.set_role(role, self.topic, "task-a")
        return handler.handle(bash(command, self.work), coordinator.Context({}))

    def assert_consent(self, command, role, repository="example/other"):
        answer = self.decide(outbound, command, role)
        self.assertIsNotNone(answer)
        self.assertEqual(answer["decision"], "ask" if role == "manager" else "deny")
        if role == "manager":
            self.assertIn("\nАдресат: " + repository + "\n", answer["reason"])
            self.assertIn("--repo " + repository, answer["reason"])
            self.assertIn("Synthetic publication.", answer["reason"])
        return answer

    def test_assigned_repository_does_not_inherit_the_origin_exemption(self):
        for role in ("executor", "researcher", "manager"):
            for prefix in ("GH_REPO=example/other ", "env GH_REPO=example/other "):
                with self.subTest(role=role, prefix=prefix):
                    self.assert_consent(prefix + "gh issue comment 1 --body-file body.md", role)

    def test_inherited_repository_controls_exemption_and_consent(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/other"}):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(role=role):
                    self.assert_consent("gh issue comment 1 --body-file body.md", role)

    def test_manager_question_names_the_effective_repository_without_exemptions(self):
        os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = ""
        for prefix, inherited in (("GH_REPO=example/other ", ""), ("", "example/other")):
            with self.subTest(prefix=prefix, inherited=inherited), mock.patch.dict(os.environ, {"GH_REPO": inherited}):
                self.assert_consent(prefix + "gh issue comment 1 --body-file body.md", "manager")

    def test_explicit_repository_overrides_assigned_and_inherited_values(self):
        for role in ("executor", "researcher", "manager"):
            for flag in ("--repo example/owned", "--repo=example/owned", "-Rexample/owned"):
                with self.subTest(role=role, flag=flag), mock.patch.dict(os.environ, {"GH_REPO": "example/other"}):
                    self.assert_consent("GH_REPO=example/other gh issue comment 1 " + flag + " --body-file body.md", role, "example/owned")
            with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
                self.assert_consent("GH_REPO=example/owned gh issue comment 1 --repo example/other --body-file body.md", role)

    def test_command_assignment_overrides_inherited_repository_without_leaking(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(role=role):
                    self.assert_consent("GH_REPO=example/other gh issue comment 1 --body-file body.md", role)
            os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = ""
            answer = self.decide(outbound, "GH_REPO=example/other gh issue comment 1 --body-file body.md; gh issue comment 2 --body-file body.md", "manager")
            self.assertEqual(answer["decision"], "ask")
            self.assertIn("Дія й адресат: gh issue comment 1 --repo example/other", answer["reason"])
            self.assertIn("Дія й адресат: gh issue comment 2 --repo example/owned", answer["reason"])

    def test_unknown_repository_never_falls_back_to_an_owned_origin(self):
        for value in ("$UNRESOLVED_REPOSITORY", "?", "invalid", "other.invalid/example/owned"):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(value=value, role=role), mock.patch.dict(os.environ, {"GH_REPO": value}):
                    answer = self.decide(outbound, "gh issue comment 1 --body-file body.md", role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")

    def test_owned_override_and_empty_override_use_the_effective_repository(self):
        for role in ("executor", "researcher", "manager"):
            with self.subTest(role=role), mock.patch.dict(os.environ, {"GH_REPO": "GitHub.com/Example/Owned"}):
                with mock.patch.object(outbound, "repo_of", return_value="example/other"):
                    self.assertIsNone(self.decide(outbound, "gh issue comment 1 --body-file missing.md", role))
            with mock.patch.dict(os.environ, {"GH_REPO": "example/other"}):
                self.assert_consent("GH_REPO= gh issue comment 1 --body-file body.md", role, "example/owned")

    def test_api_endpoint_remains_the_recipient_before_repository_overrides(self):
        with mock.patch.dict(os.environ, {"GH_REPO": "example/owned"}):
            for role in ("executor", "researcher", "manager"):
                with self.subTest(role=role):
                    self.assert_consent("gh api repos/example/other/issues/1/comments -Fbody=@body.md", role)
        with mock.patch.dict(os.environ, {"GH_REPO": "example/other"}):
            for role in ("executor", "researcher", "manager"):
                self.assert_consent("gh api repos/example/owned/issues/1/comments -Fbody=@body.md", role, "example/owned")

    def test_clone_option_values_are_not_write_destinations(self):
        source = shlex.quote(str(self.outside))
        options = ("--depth 1", "--depth=1", "--branch synthetic", "-b synthetic", "-bsynthetic", "--origin upstream",
                   "--shallow-since yesterday", "--filter blob:none", "--reference " + source, "--config synthetic.flag=value")
        for role in ("executor", "researcher"):
            for option in options:
                with self.subTest(role=role, option=option):
                    self.assertIsNone(self.decide(write_scope, "git clone " + option + " " + source, role))

    def test_clone_explicit_outside_destinations_are_still_refused(self):
        for role in ("executor", "researcher"):
            for option in ("--depth 1", "--depth=1"):
                with self.subTest(role=role, option=option):
                    answer = self.decide(write_scope, "git clone " + option + " https://example.invalid/source.git " + shlex.quote(str(self.outside / "copy")), role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")

    def test_clone_separate_metadata_is_a_write_destination(self):
        for role in ("executor", "researcher"):
            for option in ("--separate-git-dir " + shlex.quote(str(self.outside / "metadata")), "--separate-git-dir=" + shlex.quote(str(self.outside / "metadata"))):
                with self.subTest(role=role, option=option):
                    answer = self.decide(write_scope, "git clone " + option + " https://example.invalid/source.git own-clone", role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")

    def test_clone_option_terminator_and_explicit_local_destination_pass(self):
        source = shlex.quote(str(self.outside))
        for role in ("executor", "researcher"):
            for tail in ("--depth 1 -- " + source, "--depth=1 " + source + " own-clone"):
                with self.subTest(role=role, tail=tail):
                    self.assertIsNone(self.decide(write_scope, "git clone " + tail, role))
