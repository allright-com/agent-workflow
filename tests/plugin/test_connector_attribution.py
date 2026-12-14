import importlib
import io
import json
import os
import shlex
import subprocess
from unittest.mock import patch

from tests.plugin.helpers import IsolatedTestCase, ROOT, fake_handler
from tests.plugin.test_coordinator import run

from agent_workflow.hooks import coordinator


class HookCase(IsolatedTestCase):
    def pretool(self, tool, fields, cwd=None):
        event = {"tool_name": tool, "tool_input": fields, "cwd": str(cwd or self.tmp)}
        output = io.StringIO()
        self.assertEqual(coordinator.main(["coordinator.py", "PreToolUse"], io.StringIO(json.dumps(event)), output), 0)
        return (json.loads(output.getvalue()).get("hookSpecificOutput", {}) if output.getvalue() else {})

    def configure(self, **options):
        for key, value in options.items():
            os.environ[f"CLAUDE_PLUGIN_OPTION_{key.upper()}"] = value


class ConnectorGuardTest(HookCase):
    def test_read_verbs_allow_without_a_prompt(self):
        for role in ("executor", "researcher", "manager"):
            self.set_role(role)
            for action in ("get", "get_item", "list_items", "search_items", "read_item", "fetch-item", "get.item",
                           "find_items", "describe_item", "show_item", "viewItem", "getURLDetails", "getSqlSchema",
                           "get_or_find_item"):
                with self.subTest(role=role, action=action):
                    answer = self.pretool(f"mcp__sample__{action}", {})
                    self.assertEqual(answer.get("permissionDecision"), "allow")

    def test_mixed_and_generic_actions_require_permission(self):
        for role, decision in (("executor", "deny"), ("researcher", "deny"), ("manager", "ask")):
            self.set_role(role)
            for action in ("get_or_create_item", "getOrCreateContact", "fetch-and-update-item", "getURLAndPOSTItem",
                           "find.or.remove.item", "get_or_query_items", "query", "query_items", "execute", "run",
                           "sql"):
                with self.subTest(role=role, action=action):
                    tool = f"mcp__sample__{action}"
                    answer = self.pretool(tool, {})
                    self.assertEqual(answer.get("permissionDecision"), decision)
                    self.assertIn(tool, answer["permissionDecisionReason"])
                    if decision == "deny":
                        self.assertIn("mcp_allow", answer["permissionDecisionReason"])

    def test_mutation_and_execution_words_prevent_automatic_allow(self):
        self.set_role("executor")
        for word in ("create", "update", "delete", "remove", "set", "put", "post", "patch", "write", "insert",
                     "upsert", "add", "send", "move", "copy", "rename", "share", "trash", "archive", "publish",
                     "execute", "run", "invoke", "apply", "import", "save", "replace", "upload", "trigger"):
            with self.subTest(word=word):
                answer = self.pretool(f"mcp__sample__get_and_{word}_item", {})
                self.assertEqual(answer.get("permissionDecision"), "deny")

    def test_unknown_actions_are_refused_for_background_roles(self):
        for role in ("executor", "researcher"):
            self.set_role(role)
            for action in ("update_item", "execute_sql_readonly", "download_items", "listening_start", "get__update_item"):
                with self.subTest(role=role, action=action):
                    answer = self.pretool(f"mcp__get_items__{action}", {})
                    self.assertEqual(answer.get("permissionDecision"), "deny")
                    self.assertIn("mcp_allow", answer["permissionDecisionReason"])
                    self.assertIn("Людина", answer["permissionDecisionReason"])

    def test_write_asks_manager_for_consent(self):
        self.set_role("manager")
        tool = "mcp__sample__update_item"
        answer = self.pretool(tool, {"id": 1})
        self.assertEqual(answer.get("permissionDecision"), "ask")
        self.assertIn(tool, answer["permissionDecisionReason"])

    def test_allow_and_deny_use_full_name_patterns_and_deny_has_priority(self):
        self.configure(mcp_allow=(" mcp__Sample__update_* , mcp__sample__execute_sql_readonly , "
                                  "mcp__sample__search_and_archive_items,mcp__sample__get_item"),
                       mcp_deny="mcp__Sample__update_private,mcp__sample__get_*")
        self.set_role("executor")
        for tool in ("mcp__Sample__update_public", "mcp__sample__execute_sql_readonly",
                     "mcp__sample__search_and_archive_items"):
            self.assertEqual(self.pretool(tool, {}).get("permissionDecision"), "allow", tool)
        mismatch = self.pretool("mcp__sample__update_public", {})
        self.assertEqual(mismatch.get("permissionDecision"), "deny")
        self.assertIn("mcp_allow", mismatch["permissionDecisionReason"])
        self.set_role("manager")
        for tool in ("mcp__Sample__update_private", "mcp__sample__get_item"):
            answer = self.pretool(tool, {})
            self.assertEqual(answer.get("permissionDecision"), "deny", tool)
            self.assertIn("mcp_deny", answer["permissionDecisionReason"])

    def test_sessions_without_a_role_keep_native_permissions(self):
        self.configure(mcp_deny="mcp__*")
        self.assertEqual(self.pretool("mcp__sample__get_item", {}), {})

    def test_allow_cannot_override_another_guard(self):
        self.set_role("manager")
        modules, _ = coordinator.discover()
        event = {"tool_name": "mcp__sample__get_item", "tool_input": {}}
        for decision in ("ask", "deny"):
            other = fake_handler("other_guard", ["PreToolUse"], kind="guard", answer={"decision": decision})
            output = json.loads(run("PreToolUse", event, [*modules, other]))["hookSpecificOutput"]
            self.assertEqual(output["permissionDecision"], decision)
        self.assertEqual(self.pretool(event["tool_name"], {}).get("permissionDecision"), "allow")

    def test_connector_handler_exception_blocks_write(self):
        self.set_role("manager")
        self.configure(mcp_allow="mcp__sample__update_item")
        tool = "mcp__sample__update_item"
        self.assertEqual(self.pretool(tool, {}).get("permissionDecision"), "allow")
        with patch("agent_workflow.hooks.handlers.connectors.fnmatchcase", side_effect=RuntimeError("test failure")):
            answer = self.pretool(tool, {})
        self.assertEqual(answer.get("permissionDecision"), "deny")
        self.assertIn("test failure", answer["permissionDecisionReason"])

    def test_connector_handler_import_failure_blocks_write(self):
        self.set_role("manager")
        self.configure(mcp_allow="mcp__sample__update_item")
        original = importlib.import_module

        def broken_import(name, *args, **kwargs):
            if name.endswith(".connectors"):
                raise ImportError("test import failure")
            return original(name, *args, **kwargs)

        with patch.object(coordinator.importlib, "import_module", side_effect=broken_import):
            answer = self.pretool("mcp__sample__update_item", {})
        self.assertEqual(answer.get("permissionDecision"), "deny")
        self.assertIn("test import failure", answer["permissionDecisionReason"])


class CommitMessageGuardTest(HookCase):
    def setUp(self):
        super().setUp()
        self.set_role("executor")
        self.message = self.tmp / "commit message.txt"
        self.message.write_text("Update items\n\nCo-Authored-By: Sam River <sam@example.test>\n", encoding="utf-8")

    def bash(self, command):
        return self.pretool("Bash", {"command": command})

    def test_co_author_in_message_file_and_trailer_is_denied(self):
        commands = (
            "git commit -m 'Update items' -m 'Co-Authored-By: Sam River <sam@example.test>'",
            "git commit -am'Update items\n\nco-authored-by: Sam River <sam@example.test>'",
            f"git -C {shlex.quote(str(self.tmp))} commit --file='commit message.txt'",
            "git commit -F 'commit message.txt'",
            "git commit -t 'commit message.txt'",
            "git commit -m 'Update items' --trailer 'Co-Authored-By=Sam River <sam@example.test>'",
            "git commit -m 'Update items' --trailer='Co-Authored-By: Sam River <sam@example.test>'",
        )
        for command in commands:
            with self.subTest(command=command):
                answer = self.bash(command)
                self.assertEqual(answer.get("permissionDecision"), "deny")
                self.assertIn("allow_co_authored_by", answer["permissionDecisionReason"])

    def test_plain_messages_and_explicit_coauthor_opt_in_pass(self):
        self.assertEqual(self.bash("git commit -m 'Update items' --trailer 'Assisted-by: Claude Code'"), {})
        self.assertEqual(self.bash("git commit -m 'Mention Co-Authored-By: in the handbook'"), {})
        self.message.write_text("Update items\n\nAssisted-by: Claude Code\n", encoding="utf-8")
        self.assertEqual(self.bash("git commit -F 'commit message.txt'"), {})
        self.configure(allow_co_authored_by="true")
        self.assertEqual(self.bash("git commit -m 'Co-Authored-By: Sam River <sam@example.test>'"), {})

    def test_an_unavailable_message_cannot_be_checked(self):
        for source in ("missing.txt", "-"):
            answer = self.bash(f"git commit -F {source}")
            self.assertEqual(answer.get("permissionDecision"), "deny")
            self.assertIn("Не вдалося прочитати повідомлення", answer["permissionDecisionReason"])

    def test_commit_arguments_follow_bash_quoting_and_git_option_abbreviations(self):
        trailer = "Co-Authored-By: Sam River <sam@example.test>"
        message = shlex.quote("Update items\n\n" + trailer)
        for command in (
            f"git \\\n  commit -m {message}",
            f"git com\\\nmit -m {message}",
            f'git commit -m "Update items\n\nCo-Au\\\nthored-By: Sam River <sam@example.test>"',
            f"git commit -m $'Update items\\n\\n{trailer}'",
            f"git commit --mess={message}",
            f"git commit -m 'Update items' --tra {shlex.quote(trailer)}",
            f"bash <<'EOF'\ngit commit -m {message}\nEOF",
        ):
            with self.subTest(command=command):
                answer = self.bash(command)
                self.assertEqual(answer.get("permissionDecision"), "deny")
                self.assertIn("allow_co_authored_by", answer["permissionDecisionReason"])
        self.assertEqual(self.bash(r"git commit -m $'Update items\n\nAssisted-by: Claude Code'"), {})

    def test_message_file_written_in_the_same_call_requires_a_separate_call(self):
        self.message.write_text("Update items\n", encoding="utf-8")
        file = shlex.quote(self.message.name)
        alias = self.tmp / "alias.txt"
        alias.symlink_to(self.message)
        for command in (
            f"printf 'New message' > {file} && git commit -F {file}",
            f"printf 'New message' >> {file} && git commit -F {file}",
            f"printf 'New message' | tee {file}; git commit --file={file}",
            f"cat <<'EOF' > {file}\nNew message\nEOF\ngit commit -F {file}",
            f"tee alias.txt <<'EOF'\nNew message\nEOF\ngit commit -F {file}",
            f"git commit -F {file} > {file}",
        ):
            with self.subTest(command=command):
                answer = self.bash(command)
                self.assertEqual(answer.get("permissionDecision"), "deny")
                self.assertIn("окремим викликом Bash", answer["permissionDecisionReason"])
        self.assertEqual(self.bash(f"git commit -F {file}"), {})
        self.assertEqual(self.bash(f"printf 'Note' > notes.txt && git commit -F {file}"), {})
        self.assertEqual(self.message.read_text(encoding="utf-8"), "Update items\n")


class PushAttributionGuardTest(HookCase):
    identity = "Taylor Wood <taylor@example.test>"
    colleague = "Sam River <sam@example.test>"

    def setUp(self):
        super().setUp()
        topic = self.make_topic(task="demo")
        self.set_role("executor", topic, "demo")
        self.repo = topic / "work" / "demo" / "sample repo"
        self.repo.mkdir(parents=True)
        isolated = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
        isolated.start()
        self.addCleanup(isolated.stop)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", "https://example.test/example/sample.git")
        self.commit("Base")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "-b", "feature")
        self.configure(commit_author=self.identity)

    def git(self, *args, committer=identity):
        name, email = committer[:-1].rsplit(" <", 1)
        env = dict(os.environ, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
        result = subprocess.run(["git", "-C", str(self.repo), "-c", f"core.hooksPath={os.devnull}",
                                 "-c", f"user.name={name}", "-c", f"user.email={email}", *args],
                                env=env, capture_output=True, check=True, text=True)
        return result.stdout.strip()

    def commit(self, message, author=identity, committer=identity):
        self.git("commit", "--allow-empty", "--author", author, "-qm", message, committer=committer)
        return self.git("rev-parse", "HEAD")

    def bash(self, command, cwd=None):
        return self.pretool("Bash", {"command": command}, cwd or self.repo)

    def assert_bad_attribution(self, command, sha, cwd=None):
        answer = self.bash(command, cwd)
        self.assertEqual(answer.get("permissionDecision"), "deny")
        reason = answer["permissionDecisionReason"]
        for fragment in ("commit_author", sha[:12], "--amend --no-edit --author=", "GIT_COMMITTER_EMAIL", "--amend -m"):
            self.assertIn(fragment, reason)

    def test_correct_author_and_committer_pass(self):
        self.commit("Feature")
        self.assertEqual(self.bash("git push"), {})
        self.assertEqual(self.bash("git push -u origin feature"), {})

    def test_wrong_author_is_denied_with_the_commit_and_correction(self):
        sha = self.commit("Authored by colleague", author=self.colleague)
        command = f"git -C {shlex.quote(str(self.repo))} push --force-with-lease origin HEAD:feature"
        self.assert_bad_attribution(command, sha, self.repo.parent)

    def test_wrong_committer_is_denied_even_behind_the_tip(self):
        sha = self.commit("Committed by colleague", committer=self.colleague)
        self.commit("Feature")
        self.assert_bad_attribution("git push origin feature", sha)
        self.configure(commit_author="")
        self.assertEqual(self.bash("git push origin feature"), {})

    def test_push_checks_author_and_committer_after_line_continuations(self):
        for identity in ("author", "committer"):
            with self.subTest(identity=identity):
                sha = self.commit("Feature", **{identity: self.colleague})
                self.assert_bad_attribution("git \\\n  push origin HEAD", sha)
                self.git("reset", "--hard", "refs/remotes/origin/main")

    def test_reading_branches_and_remotes_does_not_hide_push_sources(self):
        self.commit("Feature")
        for query in ("branch", "branch --show-current", "branch -a", "branch -r", "branch -v",
                      "branch --list 'feat*'", "remote", "remote -v", "remote get-url origin",
                      "remote show origin", "status"):
            with self.subTest(query=query):
                self.assertEqual(self.bash(f"git {query} && git push origin HEAD"), {})

        for change in ("branch -f feature HEAD", "branch new", "remote add new https://example.test/new",
                       "remote set-url origin https://example.test/new"):
            with self.subTest(change=change):
                answer = self.bash(f"git {change} && git push origin HEAD")
                self.assertEqual(answer.get("permissionDecision"), "deny")
                self.assertIn("Не вдалося визначити, які коміти", answer["permissionDecisionReason"])

    def test_other_branch_and_configured_refspec_are_checked(self):
        self.git("checkout", "-q", "-b", "other")
        sha = self.commit("Other branch", author=self.colleague)
        self.git("checkout", "-q", "feature")
        self.assert_bad_attribution("git push origin other:feature", sha)
        self.assert_bad_attribution("git push --all origin", sha)
        self.git("config", "remote.origin.push", "refs/heads/other:refs/heads/feature")
        self.assert_bad_attribution("git push origin", sha)

    def test_tag_sources_are_checked_and_ref_deletions_send_no_commits(self):
        sha = self.commit("Local only", author=self.colleague)
        self.git("tag", "private-tag", sha)
        self.assert_bad_attribution("git push origin --tags", sha)
        self.assertEqual(self.bash("git push origin --delete feature"), {})
        self.assertEqual(self.bash("git push origin :refs/heads/feature"), {})

    def test_amend_and_reuse_check_the_existing_message(self):
        self.commit("Local only\n\nCo-Authored-By: Sam River <sam@example.test>")
        for command in ("git commit --amend --no-edit", "git commit -C HEAD", "git commit --reedit-message=HEAD"):
            with self.subTest(command=command):
                answer = self.bash(command)
                self.assertEqual(answer.get("permissionDecision"), "deny")
                self.assertIn("allow_co_authored_by", answer["permissionDecisionReason"])
        self.assertEqual(self.bash("git commit --amend -m 'Preserve authorship'"), {})

    def test_colleague_history_in_a_remote_branch_does_not_block_merge(self):
        self.git("checkout", "-q", "main")
        sha = self.commit("Colleague on main", author=self.colleague, committer=self.colleague)
        self.git("checkout", "-q", "feature")
        self.commit("Feature")
        self.git("merge", "-q", "--no-ff", "--no-edit", "main")
        self.assert_bad_attribution("git push origin feature", sha)
        self.git("update-ref", "refs/remotes/upstream/main", sha)
        self.assertEqual(self.bash("git push origin feature"), {})

    def test_unknown_sources_are_denied(self):
        for command in ("git push origin no-such-branch", "git push origin :",
                        "git commit -m Feature && git push origin feature"):
            with self.subTest(command=command):
                answer = self.bash(command)
                self.assertEqual(answer.get("permissionDecision"), "deny")
                self.assertIn("Не вдалося визначити, які коміти", answer["permissionDecisionReason"])

    def test_invalid_configured_identity_is_reported(self):
        self.configure(commit_author="Taylor Wood")
        answer = self.bash("git push origin feature")
        self.assertEqual(answer.get("permissionDecision"), "deny")
        self.assertIn("Імʼя <пошта>", answer["permissionDecisionReason"])


class RoleAttributionSettingsTest(HookCase):
    def test_all_roles_define_attribution_without_session_links(self):
        expected = {"commit": "Assisted-by: Claude Code", "pr": "", "sessionUrl": False}
        for role in ("executor", "manager", "researcher"):
            settings = json.loads((ROOT / "roles" / f"{role}.settings.json").read_text(encoding="utf-8"))
            self.assertEqual(settings.get("attribution"), expected, role)
