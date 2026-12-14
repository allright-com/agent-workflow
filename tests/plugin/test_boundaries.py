import os
from pathlib import Path

from tests.plugin.helpers import ROOT, IsolatedTestCase

from agent_workflow.hooks import coordinator, shell
from agent_workflow.hooks.handlers import outbound, write_scope


def bash(command, cwd):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)}


def edit(path, cwd, tool="Write"):
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {key: str(path)}, "cwd": str(cwd)}


class ShellTest(IsolatedTestCase):
    def names(self, command, cwd="/w"):
        return [(simple.program, simple.args) for simple in shell.commands(command, Path(cwd), {"HOME": "/srv/u"})]

    def test_operators_quotes_and_wrappers(self):
        self.assertEqual(self.names("a 'x y' && b \"z\" | c; d"), [("a", ["x y"]), ("b", ["z"]), ("c", []), ("d", [])])
        self.assertEqual(self.names("sudo -u root env A=1 timeout 5 git status"), [("git", ["status"])])
        self.assertEqual(self.names("nice -n 3 git push"), [("git", ["push"])])

    def test_quoted_heredoc_body_is_data(self):
        heredoc = "cat > f <<'EOF'\ngit push\n> /etc/x\nEOF\necho ok"
        self.assertEqual(self.names(heredoc), [("cat", []), ("echo", ["ok"])])

    def test_line_continuations_respect_shell_quotes(self):
        continuation = "\\\n"
        command = f"""pri{continuation}ntf "one{continuation}two" 'three{continuation}four'"""
        self.assertEqual(self.names(command), [("printf", ["onetwo", "three" + continuation + "four"])])

    def test_nested_shell_and_substitution(self):
        self.assertIn(("git", ["push"]), self.names("bash -c 'git push'"))
        self.assertIn(("git", ["push"]), self.names("echo $(git push)"))

    def test_shell_options_come_before_the_script_source(self):
        for command in ("bash -o pipefail -c 'git push'", "bash -c -e 'git push'",
                        "bash -eo pipefail <<'EOF'\ngit push\nEOF", "sh -s -- first <<'EOF'\ngit push\nEOF"):
            with self.subTest(command=command):
                self.assertIn(("git", ["push"]), self.names(command))
        self.assertNotIn(("git", ["push"]), self.names("bash --rcfile rc script.sh <<'EOF'\ngit push\nEOF"))

    def test_cd_changes_cwd_and_subshell_restores_it(self):
        simples = shell.commands("cd sub && touch a; (cd /x && touch b); touch c", Path("/w"), {})
        cwds = {name: {str(simple.cwd) for simple in simples if simple.program == "touch" and simple.args == [name]}
                for name in ("a", "b", "c")}
        self.assertEqual(cwds, {"a": {"/w/sub"}, "b": {"/x"}, "c": {"/w/sub"}})

    def test_unclosed_quote_raises(self):
        with self.assertRaises(ValueError):
            shell.commands("echo 'oops", Path("/w"), {})

    def test_expand_known_and_unknown(self):
        self.assertEqual(shell.expand(shell.Word("$HOME/x"), {"HOME": "/h"}), "/h/x")
        self.assertIsNone(shell.expand(shell.Word("$NOPE/x"), {}))
        self.assertIsNone(shell.expand(shell.Word("$(date)", True), {}))
        self.assertEqual(shell.expand(shell.Word("~/x"), {"HOME": "/h"}), "/h/x")

    def test_descriptor_redirect_is_not_a_file(self):
        self.assertFalse(shell.writes_file("2>&", shell.Word("1")))
        self.assertTrue(shell.writes_file("2>", shell.Word("log")))
        self.assertFalse(shell.writes_file("<", shell.Word("in")))


class OutboundTest(IsolatedTestCase):
    def decide(self, role, command, cwd=None):
        if role:
            self.set_role(role, self.make_topic())
        else:
            os.environ.pop("AW_ROLE", None)
        ctx = coordinator.Context({})
        return outbound.handle(bash(command, cwd or self.tmp), ctx)

    def test_covered_actions(self):
        for command in ("gh pr create --title t --body b", "gh issue comment 3 --body x",
                        "gh release create v1 --notes x", "gh api repos/a/b/issues -fbody=x",
                        "gh api repos/a/b/issues --input missing.json"):
            self.assertEqual(self.decide("executor", command)["decision"], "deny", command)

    def test_uncovered_actions_pass_like_the_reference(self):
        for command in ("git push origin main", "git -C repo push", "gh release create v1", "gh repo create a/b",
                        "gh api repos/a/b/issues -f title=x", "gh api -X PATCH repos/a/b", "npm publish",
                        "twine upload dist/*", "yarn npm publish", "curl -d x=1 https://h", "curl -X DELETE https://h/a",
                        "curl -T f https://h", "wget --post-file=f https://h", "ssh host uptime",
                        "scp a host:/b", "rsync -a dir/ user@host:dir/", "bash -c 'git push'"):
            self.assertIsNone(self.decide("executor", command), command)

    def test_reads_and_local_work_pass(self):
        for command in ("git status", "git log -p", "gh pr view 3", "gh pr list", "gh api repos/a/b",
                        "gh api -X GET search/issues -f q=x", "curl -sS https://h", "curl -I https://h",
                        "wget https://h/file", "rsync -a src/ dst/", "npm test", "yarn npm info x", "ssh -V",
                        "echo 'git push' > notes.md", "cat <<'EOF'\ngit push\nEOF"):
            self.assertIsNone(self.decide("executor", command), command)

    def test_manager_is_asked_with_body_file(self):
        body = self.tmp / "body.md"
        body.write_text("Текст для колег.\n", encoding="utf-8")
        answer = self.decide("manager", "gh pr create --repo example/project --head synthetic --title t --body-file body.md", cwd=self.tmp)
        self.assertEqual(answer["decision"], "ask")
        self.assertIn("Текст для колег.", answer["reason"])
        self.assertIn("gh pr create", answer["reason"])

    def test_body_beyond_the_old_limit_is_shown_in_full(self):
        body = self.tmp / "long.md"
        body.write_text("я" * 5000, encoding="utf-8")
        reason = self.decide("manager", "gh issue create --repo example/project --body-file long.md", cwd=self.tmp)["reason"]
        self.assertIn("я" * 5000, reason)

    def test_no_role_is_untouched(self):
        self.assertIsNone(self.decide(None, "git push"))

    def test_researcher_refusal_names_next_step(self):
        (self.tmp / "body.md").write_text("Synthetic body", encoding="utf-8")
        reason = self.decide("researcher", "gh issue comment 1 --repo example/project --body-file body.md")["reason"]
        self.assertIn("менеджер", reason)
        self.assertIn("здачі", reason)


class WriteScopeTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="report-3")
        self.work = self.topic / "work" / "report-3"
        self.work.mkdir(parents=True)

    def decide(self, role, event):
        self.set_role(role, self.topic, "report-3" if role != "manager" else None)
        if role == "manager":
            os.environ.pop("AW_WORKDIR", None)
            os.environ.pop("AW_TASK", None)
        return write_scope.handle(event, coordinator.Context({}))

    def test_executor_writes_only_in_workdir_delivery_and_temp(self):
        delivery = self.topic / "records" / "report-3" / "delivery.md"
        for event in (edit(self.work / "a.py", self.work), edit(delivery, self.work),
                      bash("echo x > out.txt; sed -i 's/a/b/' out.txt", self.work),
                      bash("mv draft.md ../../records/report-3/delivery.md", self.work),
                      bash("echo x > /tmp/scratch && echo y 2>/dev/null", self.work)):
            self.assertIsNone(self.decide("executor", event), event)
        for event in (edit(self.topic / "topic.md", self.work), edit(self.topic / "current" / "p.md", self.work),
                      edit(self.topic / "records" / "report-3" / "brief.md", self.work),
                      bash("echo x > ../../current/p.md", self.work), bash("cp a /etc/x", self.work),
                      bash("cd ../.. && rm -rf current", self.work),
                      bash('f=$(mktemp); echo x > "$f"', self.work),
                      bash('echo x > "$UNKNOWN_DIR/f"', self.work),
                      bash("tee ../other/x < a", self.work), edit(self.topic / "nb.ipynb", self.topic, "NotebookEdit")):
            with self.subTest(event=event):
                answer = self.decide("executor", event)
                self.assertEqual(answer and answer["decision"], "deny")

    def test_delivery_heredoc_keeps_the_write_target_and_skips_literal_payload(self):
        for command in ("cat > records/report-3/delivery.md <<'EOF'", "cat > records/report-3/delivery.md <<EOF",
                        "cat > records/report-3/delivery.md << 'EOF'", "tee records/report-3/delivery.md <<EOF"):
            with self.subTest(command=command):
                delivery = command + "\n# Report\n\n> - Synthetic evidence\nEOF\n"
                self.assertIsNone(self.decide("executor", bash(delivery, self.topic)))
                wrong_target = delivery.replace("delivery.md", "brief.md", 1)
                self.assertEqual(self.decide("executor", bash(wrong_target, self.topic))["decision"], "deny")
                outside = delivery + "echo x > topic.md"
                self.assertEqual(self.decide("executor", bash(outside, self.topic))["decision"], "deny")

    def test_heredoc_bodies_preserve_literal_boundaries_across_multiple_inputs(self):
        command = ("cat <<'FIRST' <<-SECOND > records/report-3/delivery.md\n"
                   "Example with an unmatched ' quote\n> - Synthetic evidence\nFIRST\n"
                   "\t> - More data\n\tSECOND\n")
        self.assertIsNone(self.decide("executor", bash(command, self.topic)))
        self.assertEqual(self.decide("executor", bash(command + "touch topic.md", self.topic))["decision"], "deny")
        substituted = "cat <<EOF > records/report-3/delivery.md\n$(touch topic.md)\nEOF"
        self.assertEqual(self.decide("executor", bash(substituted, self.topic))["decision"], "deny")

    def test_heredoc_scripts_follow_the_shells_standard_input(self):
        body = "\ntouch topic.md\nEOF\n"
        for header in ("bash <<'EOF'", "sh <<EOF", "zsh <<'EOF'", "dash <<'EOF'",
                       "/bin/bash <<'EOF'", "env bash -s <<'EOF'", "cat <<'EOF' | bash",
                       "cat <<'EOF' | tee work/report-3/copy.txt | /bin/bash -s"):
            with self.subTest(header=header):
                result = self.decide("executor", bash(header + body, self.topic))
                self.assertEqual(result and result["decision"], "deny")
        for header in ("cat <<'EOF'", "cat <<EOF", "tee work/report-3/copy.txt <<'EOF'",
                       "bash script.sh <<'EOF'", "bash -c 'printf ok' <<'EOF'",
                       "bash 3<<'EOF'", "cat <<'EOF' | bash < work/report-3/script.sh"):
            with self.subTest(header=header):
                self.assertIsNone(self.decide("executor", bash(header + body, self.topic)))

    def test_here_string_read_by_a_shell_is_a_script(self):
        self.assertEqual(self.decide("executor", bash("bash <<< 'touch topic.md'", self.topic))["decision"], "deny")
        self.assertIsNone(self.decide("executor", bash("cat <<< 'touch topic.md'", self.topic)))

    def test_complete_lines_before_an_unclosed_quote_are_checked(self):
        # Bash runs every line it parsed before the one with the unmatched quote.
        result = self.decide("executor", bash("touch topic.md\necho It's done", self.topic))
        self.assertEqual(result and result["decision"], "deny")
        self.assertIsNone(self.decide("executor", bash("echo It's done\ntouch topic.md", self.topic)))

    def test_unquoted_heredoc_checks_header_and_substitutions_independently(self):
        delivery = "records/report-3/delivery.md"
        for target, body, expected in (
            ("topic.md", "It's $(printf ok)", "deny"),
            (delivery, "It's $(printf ok)", None),
            (delivery, "It's $(touch topic.md)", "deny"),
            (delivery, "It's `touch topic.md`", "deny"),
            (delivery, r"It's \$(touch topic.md)", None),
            (delivery, "It's $\\\n(touch topic.md)", "deny"),
        ):
            with self.subTest(target=target, body=body):
                command = f"cat <<EOF > {target}\n{body}\nEOF\n"
                result = self.decide("executor", bash(command, self.topic))
                self.assertEqual(result and result["decision"], expected)

    def test_delivery_and_state_reject_links_to_other_physical_files(self):
        record = self.topic / "records" / "report-3"
        delivery = record / "delivery.md"
        state = self.topic / "records" / "state" / "report-3.md"
        state.parent.mkdir()
        for file in (delivery, state):
            command = f"cat > {file.relative_to(self.topic)} <<'EOF'\ntouch topic.md\nEOF\n"
            self.assertIsNone(self.decide("executor", bash(command, self.topic)))

        delivery.symlink_to(record / "brief.md")
        state.symlink_to(self.work / "notes.md")
        for file in (delivery, state):
            for event in (edit(file, self.topic), bash(f"printf data > {file.relative_to(self.topic)}", self.topic)):
                with self.subTest(path=file.name, tool=event["tool_name"]):
                    self.assertEqual(self.decide("executor", event)["decision"], "deny")

    def test_delivery_rejects_a_link_in_the_record_directory(self):
        record = self.topic / "records" / "report-3"
        relocated = self.topic / "records" / "other"
        record.rename(relocated)
        record.symlink_to(relocated, target_is_directory=True)
        file = "records/report-3/delivery.md"
        for event in (edit(file, self.topic), bash(f"printf data > {file}", self.topic)):
            with self.subTest(tool=event["tool_name"]):
                result = self.decide("executor", event)
                self.assertEqual(result and result["decision"], "deny")

    def test_parent_steps_are_resolved_after_links_for_file_targets(self):
        record = self.topic / "records" / "report-3"
        (self.work / "reports").symlink_to(record, target_is_directory=True)
        for event in (edit("reports/../report-3/brief.md", self.work),
                      bash("printf data > reports/../report-3/brief.md", self.work)):
            with self.subTest(tool=event["tool_name"]):
                result = self.decide("executor", event)
                self.assertEqual(result and result["decision"], "deny")
        self.assertIsNone(self.decide("executor", bash("printf data > local/../note.md", self.work)))

    def test_only_the_executor_task_state_file_is_writable(self):
        directory = self.topic / "records" / "state"
        directory.mkdir()
        own = directory / "report-3.md"
        self.assertIsNone(self.decide("executor", edit(own, self.topic)))
        self.assertIsNone(self.decide("executor", bash("tee records/state/report-3.md", self.topic)))
        for role, target in (("executor", directory), ("executor", directory / "report-4.md"), ("researcher", own)):
            self.assertEqual(self.decide(role, edit(target, self.topic))["decision"], "deny")
        own.symlink_to(directory / "report-4.md")
        self.assertEqual(self.decide("executor", edit(own, self.topic))["decision"], "deny")

    def test_symlink_inside_workdir_to_outside_is_outside(self):
        outside = self.topic / "current" / "page.md"
        outside.parent.mkdir(parents=True)
        outside.write_text("x", encoding="utf-8")
        (self.work / "link.txt").symlink_to(outside)
        self.assertEqual(self.decide("executor", edit(self.work / "link.txt", self.work))["decision"], "deny")

    def test_manager_keeps_out_of_workdirs_and_asks_outside_topic(self):
        self.assertIsNone(self.decide("manager", edit(self.topic / "current" / "page.md", self.topic)))
        self.assertEqual(self.decide("manager", edit(self.work / "code.py", self.topic))["decision"], "deny")
        self.assertEqual(self.decide("manager", bash("echo x > /opt/elsewhere.md", self.topic))["decision"], "ask")
        self.assertIsNone(self.decide("manager", bash("echo x > " + str(self.tmp / "scratch.md"), self.topic)))
        answer = self.decide("manager", bash('echo x > "$(date).md"', self.topic))
        self.assertEqual(answer and answer["decision"], "ask")

    def test_no_role_is_untouched(self):
        os.environ.pop("AW_ROLE", None)
        self.assertIsNone(write_scope.handle(edit("/etc/x", self.topic), coordinator.Context({})))

    def test_plugin_templates_are_read_only_for_roles(self):
        template = ROOT / "templates" / "delivery.md"
        self.assertEqual(self.decide("executor", edit(template, self.work))["decision"], "deny")
        in_place = bash(f"sed -i 's/a/b/' '{template}'", self.work)
        self.assertEqual(self.decide("researcher", in_place)["decision"], "deny")
        self.assertEqual(self.decide("manager", edit(template, self.topic))["decision"], "ask")

    def test_unknown_cd_requires_a_literal_directory_before_writing(self):
        for command in ('cd "$SOMEWHERE" && rm -rf build', 'cd "$SOMEWHERE" && echo x > /tmp/scratch'):
            with self.subTest(command=command):
                answer = self.decide("executor", bash(command, self.work))
                self.assertEqual(answer and answer["decision"], "deny")
                self.assertIn("cd", answer["reason"])

    def test_glob_is_judged_by_its_directory(self):
        self.assertIsNone(self.decide("executor", bash("rm *.log", self.work)))
        self.assertEqual(self.decide("executor", bash("rm ../*.md", self.work))["decision"], "deny")
