"""Git destinations, repository exemptions and consent recipients use synthetic fixtures."""
from __future__ import annotations

import os
import shlex
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_boundaries import bash
from agent_workflow import config
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import outbound, write_scope


class GuardRoundFourTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="task-a")
        self.work = self.topic / "work/task-a"
        self.outside = self.topic / "shared"
        self.work.mkdir(parents=True)
        self.outside.mkdir()
        self.qout = shlex.quote(str(self.outside))
        (self.work / "body.md").write_text("Synthetic review text.\n", encoding="utf-8")

    def decide(self, handler, command, role="executor", cwd=None):
        self.set_role(role, self.topic, "task-a")
        return handler.handle(bash(command, cwd or self.work), coordinator.Context({}))

    def origin(self, directory, repository="example/project"):
        (directory / ".git/objects").mkdir(parents=True)
        (directory / ".git/refs").mkdir()
        (directory / ".git/HEAD").write_text("ref: refs/heads/synthetic\n", encoding="utf-8")
        (directory / ".git/config").write_text(
            '[core]\nrepositoryformatversion = 0\nbare = false\nhooksPath = /dev/null\n'
            '[remote "origin"]\nurl = https://github.com/' + repository + '.git\n', encoding="utf-8")

    def test_n17_git_writes_follow_global_paths_and_output(self):
        for role in ("executor", "researcher"):
            for command in (
                f"git -C {self.qout} fetch origin", f"git -C{self.qout} fetch origin",
                f"git -C {self.qout} -C child config synthetic.flag value",
                f"git --git-dir={self.qout}/.git config synthetic.flag value",
                f"git --work-tree {self.qout} checkout synthetic",
                f"GIT_DIR={self.qout}/.git git fetch origin",
                f"GIT_WORK_TREE={self.qout} git reset --hard",
                f"git -c core.worktree={self.qout} reset --hard",
                f"git log --output={self.qout}/log -1", f"git show --output {self.qout}/log",
                f"git clone https://example.invalid/project.git {self.qout}/clone",
                f"git worktree add {self.qout}/tree synthetic",
            ):
                with self.subTest(role=role, command=command):
                    answer = self.decide(write_scope, command, role)
                    self.assertIsNotNone(answer)
                    self.assertEqual(answer["decision"], "deny")
        answer = self.decide(write_scope, "git fetch origin", "manager")
        self.assertIsNotNone(answer)
        self.assertEqual(answer["decision"], "deny")

    def test_n17_git_reads_outside_and_writes_inside_pass(self):
        reads = ("status --short", "log -1", "branch -a", "branch --list synthetic*", "tag --list",
                 "hash-object local.txt", "remote -v", "remote get-url origin", "stash list", "worktree list",
                 "config --get remote.origin.url", "config --list", "apply --check change.patch")
        for role in ("executor", "researcher"):
            for tail in reads:
                with self.subTest(role=role, tail=tail):
                    self.assertIsNone(self.decide(write_scope, f"git -C {self.qout} " + tail, role))
            self.assertIsNone(self.decide(write_scope, "git fetch origin", role))
            self.assertIsNone(self.decide(write_scope, "git log --output=local.log -1", role))

    def test_n20_configured_repositories_bypass_text_checks_on_every_role(self):
        os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = "other/repository,Example/Project"
        for role in ("executor", "researcher", "manager"):
            for command in (
                "gh issue comment 1 --repo example/project --body-file body.md",
                "gh issue comment 1 -RExample/Project --body inline",
                "gh release create synthetic --repo=example/project --notes-file missing.md",
                "gh api repos/example/project/issues/1/comments -Fbody=@body.md",
            ):
                with self.subTest(role=role, command=command):
                    self.assertIsNone(self.decide(outbound, command, role))

    def test_n20_repository_from_origin_uses_the_same_exemption(self):
        self.origin(self.work)
        os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = "example/project"
        for role in ("executor", "researcher", "manager"):
            self.assertIsNone(self.decide(outbound, "gh issue comment 1 --body-file body.md", role))

    def test_n20_empty_or_different_list_keeps_consent(self):
        for value in ("", "example/other"):
            os.environ["CLAUDE_PLUGIN_OPTION_OWN_REPOS"] = value
            for role in ("executor", "researcher", "manager"):
                with self.subTest(value=value, role=role):
                    answer = self.decide(outbound, "gh issue comment 1 --repo example/project --body-file body.md", role)
                    self.assertEqual(answer["decision"], "ask" if role == "manager" else "deny")

    def test_n20_list_validation_does_not_create_broad_exemptions(self):
        key = "CLAUDE_PLUGIN_OPTION_OWN_REPOS"
        self.assertIn("own_repos", config.load({}))
        self.assertEqual(config.load({})["own_repos"], [])
        self.assertEqual(config.load({key: "Example/Project"})["own_repos"], ["example/project"])
        for raw in ('"example/project"', '*', 'example/project,1', 'https://github.com/example/project', 'broken'):
            with self.subTest(raw=raw):
                problems = []
                self.assertEqual(config.load({key: raw}, problems)["own_repos"], [])
                self.assertEqual(len(problems), 1)

    def test_n21_recipient_inferred_from_origin_is_shown_for_each_action(self):
        self.origin(self.work)
        for command in ("gh issue comment 1 --body-file body.md", "gh pr edit 42 --body-file body.md",
                        "gh release create synthetic --notes-file body.md"):
            with self.subTest(command=command):
                answer = self.decide(outbound, command, "manager")
                self.assertEqual(answer["decision"], "ask")
                self.assertIn("\nАдресат: example/project\n", answer["reason"])
                self.assertIn(command, answer["reason"])
                self.assertIn("Synthetic review text.", answer["reason"])

    def test_n21_explicit_repository_and_api_endpoint_override_origin(self):
        self.origin(self.work, "other/origin")
        for command in (
            "gh pr edit 42 --repo example/project --body-file body.md",
            "gh issue comment 1 -Rexample/project --body-file body.md",
            "gh api -X POST repos/example/project/issues/1/comments -Fbody=@body.md",
        ):
            with self.subTest(command=command):
                answer = self.decide(outbound, command, "manager")
                self.assertEqual(answer["decision"], "ask")
                self.assertIn("\nАдресат: example/project\n", answer["reason"])
                self.assertNotIn("other/origin", answer["reason"])

    def test_n21_missing_recipient_is_refused_with_a_next_step(self):
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.tmp)}):
            answer = self.decide(outbound, "gh pr edit 42 --body-file body.md", "manager")
        self.assertEqual(answer["decision"], "deny")
        self.assertIn("адресата", answer["reason"])
        self.assertIn("--repo", answer["reason"])

    def test_n21_each_action_keeps_its_own_recipient_after_cd(self):
        self.origin(self.work)
        self.origin(self.outside, "second/project")
        (self.outside / "body.md").write_text("Second synthetic body.\n", encoding="utf-8")
        command = "gh issue comment 1 --body-file body.md; cd " + self.qout + "; gh pr edit 42 --body-file body.md"
        answer = self.decide(outbound, command, "manager")
        self.assertEqual(answer["decision"], "ask")
        self.assertIn("\nАдресат: example/project\n", answer["reason"])
        self.assertIn("\nАдресат: second/project\n", answer["reason"])
        self.assertIn("Second synthetic body.", answer["reason"])
