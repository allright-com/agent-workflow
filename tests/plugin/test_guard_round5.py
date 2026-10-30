"""Exercise local push configuration and explicit GitHub publication scope without execution."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_boundaries import bash
from tests.plugin import test_guard_round4 as previous
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import outbound, write_scope


class GuardRoundFiveTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="task-a")
        self.work = self.topic / "work/task-a"
        self.manager = self.topic / "manager-repo"
        self.outside = self.topic / "work/other/repo"
        for directory in (self.work, self.manager, self.outside):
            directory.mkdir(parents=True)
        for directory in (self.work, self.manager):
            previous.GuardRoundFourTest.origin(self, directory)
            (directory / "body.md").write_text("Synthetic review text.\n", encoding="utf-8")

    def decide(self, handler, command, role="executor"):
        self.set_role(role, self.topic, "task-a")
        cwd = self.manager if role == "manager" else self.work
        return handler.handle(bash(command, cwd), coordinator.Context({}))

    def config(self, role, extra):
        cwd = self.manager if role == "manager" else self.work
        (cwd / ".git/config").write_text('[core]\nrepositoryformatversion = 0\n' + extra, encoding="utf-8")

    def test_n22_explicit_local_push_targets_are_refused_on_all_roles(self):
        for role in ("executor", "researcher", "manager"):
            for address in (str(self.outside), self.outside.as_uri(), str(self.outside.parent / "../other/repo")):
                with self.subTest(role=role, address=address):
                    answer = self.decide(write_scope, "git push " + shlex.quote(address) + " HEAD:refs/heads/synthetic", role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")

    def test_n22_remote_selection_and_url_rewrites_keep_local_targets_visible(self):
        local = str(self.outside)
        scenarios = (
            ('[remote "origin"]\nurl = "' + local + '"\n', "git push"),
            ('[remote "mirror"]\nurl = "' + local + '"\n', "git push"),
            ('[remote "origin"]\nurl = https://github.com/example/project.git\npushurl = "' + local + '"\n', "git push origin"),
            ('[remote "origin"]\npushurl = https://github.com/example/project.git\npushurl = "' + local + '"\n', "git push origin"),
            ('[remote "origin"]\nurl = https://github.com/example/project.git\n[remote "mirror"]\nurl = "' + local + '"\n[branch "synthetic"]\npushRemote = mirror\n', "git push"),
            ('[remote "origin"]\nurl = https://github.com/example/project.git\n[remote "mirror"]\nurl = "' + local + '"\n[remote]\npushDefault = mirror\n', "git push"),
            ('[remote "origin"]\nurl = https://github.com/example/project.git\n[remote "mirror"]\nurl = "' + local + '"\n[branch "synthetic"]\nremote = mirror\n', "git push"),
            ('[url "' + local + '"]\npushInsteadOf = alias:\n', "git push alias:"),
            ('[url "' + local + '"]\ninsteadOf = alias:\n', "git push alias:"),
            ('[url "https://github.com/"]\ninsteadOf = alias:\n[url "' + local + '"]\ninsteadOf = alias:project\n', "git push alias:project"),
            ('[remote "origin"]\nurl = "' + local + '"\n', "git push --repo origin HEAD"),
            ('[remote "origin"]\nurl = "' + local + '"\n', "git push --repo=origin HEAD"),
        )
        for role in ("executor", "researcher", "manager"):
            for extra, command in scenarios:
                with self.subTest(role=role, command=command, config=extra):
                    self.config(role, extra)
                    answer = self.decide(write_scope, command, role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")

    def test_n22_github_push_and_explicit_pushurl_precedence_pass(self):
        for role in ("executor", "researcher", "manager"):
            self.config(role, '[remote "origin"]\nurl = https://github.com/example/project.git\n')
            for command in ("git push https://github.com/example/project.git HEAD", "git push git@github.com:example/project.git HEAD"):
                self.assertIsNone(self.decide(write_scope, command, role))
            self.config(role, '[remote "origin"]\nurl = "' + str(self.outside) + '"\npushurl = https://github.com/example/project.git\n')
            self.assertIsNone(self.decide(write_scope, "git push origin", role))
            self.config(role, '[remote "origin"]\npushurl = https://github.com/example/project.git\n'
                        '[url "' + str(self.outside) + '"]\npushInsteadOf = https://github.com/example/project.git\n')
            self.assertIsNone(self.decide(write_scope, "git push origin", role))

    def test_n22_gitdir_pointer_and_common_config_are_read_without_running_git(self):
        for role in ("executor", "researcher", "manager"):
            cwd = self.manager if role == "manager" else self.work
            store = cwd / "metadata"
            common = cwd / "common"
            for directory in (store, common):
                directory.mkdir(exist_ok=True)
            if (cwd / ".git").is_dir():
                shutil.rmtree(cwd / ".git")
            (cwd / ".git").write_text("gitdir: metadata\n", encoding="utf-8")
            (store / "commondir").write_text("../common\n", encoding="utf-8")
            (common / "config").write_text('[remote "origin"]\nurl = "' + str(self.outside) + '"\n', encoding="utf-8")
            with mock.patch("subprocess.run", side_effect=AssertionError("push inspection must not execute commands")):
                answer = self.decide(write_scope, "git push origin", role)
            self.assertIsNotNone(answer)
            self.assertEqual(answer["decision"], "deny")

    def test_n22_missing_or_damaged_config_keeps_explicit_target_checks(self):
        for config in (b"invalid line", b"\xff", b'[remote "origin"]\nurl = "unterminated\n'):
            (self.work / ".git/config").write_bytes(config)
            self.assertIsNone(self.decide(write_scope, "git push https://github.com/example/project.git HEAD"))
            answer = self.decide(write_scope, "git push " + shlex.quote(str(self.outside)) + " HEAD")
            self.assertIsNotNone(answer)
            self.assertEqual(answer["decision"], "deny")

    def test_n23_missing_target_head_and_branch_placeholder_are_refused(self):
        for role in ("executor", "researcher", "manager"):
            for command in (
                "gh pr edit --body-file body.md", "gh issue comment --title synthetic --body-file body.md",
                "gh release edit --notes-file body.md", "gh pr create --repo example/project --body-file body.md",
                "gh api repos/example/project/branches/{branch}/comments -Fbody=@body.md",
            ):
                with self.subTest(role=role, command=command):
                    answer = self.decide(outbound, command, role)
                    self.assertEqual(answer["decision"], "deny")
                    self.assertIn("ціль", answer["reason"])

    def test_n23_explicit_target_and_head_are_bound_to_the_question(self):
        for command, target in (
            ("gh pr edit 42 --body-file body.md", "gh pr edit 42"),
            ("gh issue comment 7 --body-file body.md", "gh issue comment 7"),
            ("gh release edit synthetic --notes-file body.md", "gh release edit synthetic"),
            ("gh pr create --repo example/project --head synthetic --body-file body.md", "gh pr create --head synthetic"),
        ):
            with self.subTest(command=command):
                answer = self.decide(outbound, command, "manager")
                self.assertEqual(answer["decision"], "ask")
                self.assertIn("Дія й адресат: " + target + " --repo example/project", answer["reason"])
                self.assertIn("Synthetic review text.", answer["reason"])

    def test_n23_own_repository_exemption_precedes_scope_checks(self):
        os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = "example/project"
        for role in ("executor", "researcher", "manager"):
            self.assertIsNone(self.decide(outbound, "gh pr edit --repo example/project --body-file missing.md", role))
            self.assertIsNone(self.decide(outbound, "gh pr create --repo example/project --body inline", role))

    def test_review_lexical_outside_alias_does_not_hide_a_protected_path(self):
        alias = self.topic / "shared-alias"
        alias.symlink_to(self.work, target_is_directory=True)
        for role in ("executor", "researcher"):
            answer = self.decide(write_scope, "touch " + shlex.quote(str(alias / "target")), role)
            self.assertIsNotNone(answer)
            self.assertEqual(answer["decision"], "deny")

    def test_review_consent_is_fresh_and_guard_failure_names_github_text(self):
        self.assertIn("текст на GitHub", coordinator.broken_text("outbound", "synthetic failure"))
        self.set_role("manager", self.topic)
        event = bash("gh pr edit 42 --body-file body.md", self.manager)
        event["transcript_path"] = str(self.tmp / "unread-transcript")
        with mock.patch.object(Path, "read_text", wraps=Path.read_text) as reader:
            with mock.patch.object(outbound, "body_text", return_value=["Synthetic review text."]):
                answer = outbound.handle(event, coordinator.Context({}))
            reader.assert_not_called()
        self.assertEqual(answer["decision"], "ask")
