"""Cross-check shell input, file destinations and Git decisions at the guard boundary."""
import io
import itertools
import json
import os
import subprocess
from unittest.mock import patch

from tests.plugin.helpers import ROOT, IsolatedTestCase
from tests.plugin.test_boundaries import bash, edit

from agent_workflow.hooks import coordinator, shell
from agent_workflow.hooks.handlers import outbound, write_scope


class ShellPolicyTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.topic = self.make_topic(task="sample-1")
        self.work = self.topic / "work" / "sample-1"
        self.work.mkdir(parents=True)
        self.record = self.topic / "records" / "sample-1"
        self.delivery = "../../records/sample-1/delivery.md"
        self.state = "../../records/state/sample-1.md"
        (self.topic / "records/state").mkdir()
        self.roles = ("executor", "researcher")

    def check(self, command, decision, role="executor", reason=""):
        event = bash(command, self.work) if isinstance(command, str) else command
        with self.subTest(command=command, role=role):
            self.set_role(role, self.topic, "sample-1")
            output = io.StringIO()
            code = coordinator.main(["test", "PreToolUse"], io.StringIO(json.dumps(event)), output,
                                    discover_handlers=lambda: ([outbound, write_scope], []))
            self.assertEqual(code, 0)
            answer = json.loads(output.getvalue() or "{}").get("hookSpecificOutput", {})
            self.assertEqual(answer.get("permissionDecision"), decision, answer)
            if reason:
                self.assertIn(reason, answer["permissionDecisionReason"])

    def test_uncertain_writes_explain_the_simpler_form(self):
        for command, reason in (
            ('echo value > "$UNKNOWN_FOLDER/out"', "Write"),
            ('cd "$UNKNOWN_FOLDER" && touch out', "cd"),
            ("cat <<EOF > out\nincomplete", "heredoc"),
            ("bash -s -- 42 3<<EOF <&3\ntouch ../../topic.md\nEOF", "дескриптор"),
            ("cat <<EOF | tr a b | bash\ntouch ../../topic.md\nEOF", "конвеєр"),
            ("printf text | bash", "конвеєр"),
            ('bash -c "$UNKNOWN_SCRIPT"', "сценар"),
            ("if test -e file; then touch ../../topic.md; fi", "окрем"),
            ("for ref in main; do git push origin $ref; done", "окрем"),
            ("cp --unknown-mode source out", "cp"),
            ("cd -P missing/../other && touch out", "без `..`"),
            ("git -C missing/../other push origin HEAD", "без `..`"),
            ("git commit -m \"$(cat message)\"", "аргументи Git"),
            ("env --unrecognized=option touch /tmp/item", "env"),
            ("custom-runner git push origin HEAD", "custom-runner"),
            ("cat names | xargs touch", "xargs"),
            ("find . -exec touch file \\;", "find"),
        ):
            for role in self.roles:
                self.check(command, "deny", role, reason)
            self.check(command, "ask", "manager", reason)

    def test_documented_uncertainty_matches_the_guard(self):
        message = ("Не вдалося розібрати ціль запису. Укажи буквальний шлях до файла. "
                   "Розділи команду на окремі виклики Bash. Для запису файла скористайся `Write` або `Edit`.")
        with patch.dict(os.environ):
            os.environ.pop("UNKNOWN", None)
            self.check('echo ok > "$UNKNOWN/out"', "deny", reason=message)
        self.assertIn(message, (ROOT / "docs/plugin.md").read_text(encoding="utf-8"))

    def test_unsupported_nesting_cannot_drop_the_innermost_write(self):
        command = "touch ../../topic.md"
        for level in range(7):
            command = f"bash <<'END{level}'\n{command}\nEND{level}"
        self.check(command, "deny", reason="окрем")

    def test_numeric_arguments_and_file_descriptors_are_distinct(self):
        redirects = (">", ">>", ">|", ">&", "<>", "&>", "&>>")
        for number, quote, redirect in itertools.product(("0", "7", "42"), ("", "'", '"'), redirects):
            for gap in ((" ", "") if quote else (" ", "\t")):
                command = f"printf %s {quote}{number}{quote}{gap}{redirect}out"
                with self.subTest(command=command):
                    simple = shell.commands(command, self.work)[0]
                    self.assertEqual(simple.args, ["%s", number])
                    self.assertEqual(simple.redirects[0][0], redirect)
        for redirect in ("2>log", "2>>log", "1>&2", "2>log 1>&2", "0<input"):
            with self.subTest(redirect=redirect):
                self.assertEqual(shell.commands("echo ok " + redirect, self.work)[0].args, ["ok"])
        for number in ("4'2'", r"\42", "$'42'", "42''"):
            self.assertEqual(shell.commands(f"echo {number}>log", self.work)[0].args, ["42"])
        self.assertEqual(shell.commands("echo 42&>log", self.work)[0].args, ["42"])
        with patch.dict(os.environ, {"BRANCH": "42"}):
            args = shell.commands("""echo "$BRANCH" '$BRANCH' 2>log""", self.work)[0].args
            self.assertEqual(args, ["42", "$BRANCH"])
        self.check("git commit -m 'Explain `echo $value` in the guide'", None)

    def test_shell_stdin_with_positional_numbers(self):
        for program, number, data in itertools.product(
                ("bash -s --", "sh -s", "sh -s --"), ("7 ", "42 ", '"42"', "'42'", "'7' ", "42 0"),
                ("<<'EOF'\nprintf ok > ../../topic.md\nEOF", "<<-EOF\n\ttouch ../../topic.md\n\tEOF",
                 "<<< 'touch ../../topic.md'")):
            command = f"{program} {number}{data}"
            self.check(command, "deny")
            self.check(command.replace("../../topic.md", "result.txt"), None)

    def test_pipeline_forms_carry_stdin_to_the_reader(self):
        for pipe, reader, source in itertools.product(
                ("|", "|&", "| \\\n", "|& \\\n", "|\n", "|&\n"),
                ("bash", "sh -s -- 42", "python3 -"),
                ("<<'EOF'", "<<EOF", "<<-EOF")):
            body = "open('../../topic.md', 'w').close()" if reader == "python3 -" else "touch ../../topic.md"
            header = f"cat {source} {pipe}"
            payload = f"\n{body}\nEOF"
            command = header + payload + "\n" + reader if pipe in ("|\n", "|&\n") else header + " " + reader + payload
            for role in self.roles:
                self.check(command, "deny", role, "сценар" if reader == "python3 -" else "")
            if reader != "python3 -":
                self.check(command.replace("../../topic.md", "out"), None)
        self.check("python3 - <<'EOF'\nprint(1)\nEOF", "deny", reason="сценар")
        self.check("cat <<'EOF' |& tee note | sh\ntouch ../../topic.md\nEOF", "deny")
        self.check("cat <<'EOF' |& cat\ntouch ../../topic.md\nEOF", None)
        self.check("cat <<'EOF' |& sh < script.sh\ntouch ../../topic.md\nEOF", None)

    def test_syntax_check_does_not_execute_input_or_disable_outer_expansion(self):
        for program, option in itertools.product(("bash", "sh"), ("-n", "-en", "-o noexec")):
            check = f"{program} {option}"
            body = "\ntouch ../../topic.md\nEOF"
            for command in (f"{check} <<'EOF'{body}", f"cat <<'EOF' |& {check}{body}",
                            f"{check} -c 'touch ../../topic.md'", f"{check} <<< 'touch ../../topic.md'"):
                self.check(command, None)
            for command in (f"{check} > ../../topic.md <<'EOF'{body}", f"{check} <<EOF\n$(touch ../../topic.md)\nEOF",
                            f'{check} -c "$(touch ../../topic.md)"', f"{check} <<EOF\n`touch ../../topic.md`\nEOF",
                            f"{check} <<'EOF'{body}\ntouch ../../topic.md", f"{check} +n <<'EOF'{body}"):
                self.check(command, "deny")
        self.check("bash -n <<'EOF'\n$(touch ../../topic.md)\nEOF", None)
        self.check("sh -s -- -n <<EOF\ntouch ../../topic.md\nEOF", "deny")
        self.check("bash -o noexec +o noexec <<EOF\ntouch ../../topic.md\nEOF", "deny")
        self.check("bash -n -c 'git commit -m \"Co-Authored-By: Example\"'", None)

    def test_exception_requires_the_literal_entry_and_its_physical_file(self):
        for target in (self.delivery, self.state):
            file = self.work / target
            file.write_text("sample-1", encoding="utf-8")
            shortcut = self.topic / "latest.md"
            shortcut.symlink_to(file.resolve())
            local = self.work / "shortcut"
            local.symlink_to(file.resolve())
            for role in self.roles:
                for operation in ("rm", "unlink", "mv --force report.md", "ln -sf notes", "cp --remove-destination notes",
                                  "printf text >"):
                    self.check(f"{operation} ../../latest.md", "deny", role, "latest.md")
                self.check(edit(shortcut, self.work), "deny", role)
                self.check(edit(local, self.work), "deny", role)
                self.check("rm shortcut", None, role)
                self.check("mv shortcut copy", None, role)
                self.check("cp --remove-destination report.md shortcut", None, role)
                self.check(f"mv report.md {target}", None if role == "executor" or target == self.delivery else "deny", role)
            shortcut.unlink()
            local.unlink()

    def test_topic_entries_cannot_inherit_scratch_space_permissions(self):
        for target in (self.delivery, self.state):
            file = self.work / target
            file.symlink_to(self.tmp / "other")
            for role in self.roles:
                self.check(edit(file, self.work), "deny", role)
                self.check(f"echo result > {target}", "deny", role)
                self.check(edit(self.tmp / "other", self.work), None, role)

    def test_link_creation_and_existing_hard_links_cannot_use_one_file_exceptions(self):
        (self.work / "link").symlink_to("note")
        for target in (self.delivery, self.state):
            file = self.work / target
            source = self.work / file.name
            source.symlink_to("note")
            for role in self.roles:
                for action in ("ln", "ln -s", "ln --symbolic", "cp -s", "cp -l", "cp --link", "cp --symbolic-link",
                               "cp -a", "mv", "mv -f"):
                    self.check(f"{action} link {target} && printf text > {target}", "deny", role)
                    self.check(f"{action} -t '{file.parent}' {source.name}", "deny", role)
                self.check(f"ln ../other.md {target}", "deny", role)
            os.link(self.record / "brief.md", file)
            for role in self.roles:
                for tool in ("Write", "Edit", "NotebookEdit"):
                    self.check(edit(file, self.work, tool), "deny", role)
                self.check(f"printf text > {target}", "deny", role)
            file.unlink()
            source.unlink()
            self.check(f"printf text > {target}", None)

    def test_logical_and_physical_parent_steps(self):
        (self.work / "reports").symlink_to(self.record, target_is_directory=True)
        (self.work / "local").mkdir()
        for change, directory in itertools.product(("cd", "cd -L", "cd -P", "cd -LP", "cd -PL"), ("reports", "local")):
            physical = change.endswith("P") and directory == "reports"
            for command in (f"{change} {directory}/..", f"cd {directory} && {change} .."):
                self.check(command + " && printf content > summary.md", "deny" if physical else None)
        self.check("env -C reports/.. touch summary.md", "deny")
        self.check("cd reports/.. && touch summary.md", None)
        (self.work / "missing").symlink_to("absent-directory", target_is_directory=True)
        self.check("printf result > missing/../note", "deny", reason="без `..`")

    def test_git_discovers_the_physical_repository_for_each_directory_change(self):
        links = self.work / "links"
        (links / "old").mkdir(parents=True)
        (self.work / "cache").symlink_to(links / "old", target_is_directory=True)
        for base in (self.work, links):
            (base / "repo/.git").mkdir(parents=True)
            (base / "repo/nested").mkdir()
        for outside in (True, False):
            for base in (self.work, links):
                path = self.topic / "shared" if (base == links) == outside else self.work / "local"
                (base / "repo/.git/config").write_text(f'[remote "origin"]\nurl = {path}\n', encoding="utf-8")
            for prefix in ("-C cache/../repo", "-Ccache/../repo/nested", "-C cache -C ../repo", "-C links/repo"):
                self.check(f"git {prefix} push origin HEAD", "deny" if outside else None)
            self.check("git -C repo push origin HEAD", None if outside else "deny")
        (self.topic / "shortcut").symlink_to(self.work, target_is_directory=True)
        self.check("git -C ../../shortcut fetch origin", "deny")

    def test_destination_directory_uses_each_basename(self):
        source = self.work / "input"
        source.mkdir()
        (source / "message.txt").write_text("Co-Authored-By: Example\n", encoding="utf-8")
        message = self.work / "message.txt"
        message.write_text("Original", encoding="utf-8")
        for program, args, flag in itertools.product(
                ("cp", "mv", "install -m 644"),
                ("input/message.txt .", "-t . input/message.txt", "-t. input/message.txt",
                 "--target-directory=. other input/message.txt", "other input/message.txt --target-directory ."),
                ("-F message.txt", "--file=message.txt", "--file message.txt", "-t message.txt")):
            self.check(f"{program} {args} && git commit {flag}", "deny", reason="окремим викликом Bash")
        for program in ("cp", "mv", "install"):
            self.check(f"{program} input/message.txt other.txt && git commit -F message.txt", None)
        message.unlink()
        message.symlink_to(self.topic / "topic.md")
        self.check("cp input/message.txt .", "deny")
        self.check("cp -t . input/message.txt", "deny")

    def test_git_output_and_unresolved_changes_require_a_separate_commit(self):
        (self.work / "message").write_text("Original", encoding="utf-8")
        os.link(self.work / "message", self.work / "alias")
        for command in ("git log --output=message", "git diff --output message", "git format-patch -o . HEAD",
                        "git format-patch --output-directory=. HEAD", "git -C . show --output=message",
                        "git log --output=alias", "git checkout -- message", "generate-report", "python3 prepare.py",
                        "cp -R input .", "touch message", "printf updated > message"):
            for pattern in ("{} && git commit -F message", "git commit --file=message | {}"):
                self.check(pattern.format(command), "deny", reason="окремим викликом Bash")
        for command in ("git log --output=other", "git diff --output other", "git status", "cat message",
                        "cp input other", "echo text > other", "git branch --list"):
            self.check(command + " && git commit -F message", None)
        for verb in ("log --output=", "diff --output ", "format-patch -o ", "format-patch --output-directory="):
            self.check(f"git {verb}../../shared", "deny")
        self.check("git commit -F message", None)
        self.check("bash -s -- 42 <<'EOF'\ngit commit -F message\nEOF", None)
        self.check("cat <<'EOF' |& sh\ngit commit -F message\nEOF", None)
        self.check("bash -n -c 'echo changed > message' && git commit -F message", None)
        self.check("git commit --file=message > message", "deny", reason="окремим викликом Bash")
        (self.work / "message").write_text("Subject\n\nCo-Authored-By: Example\n", encoding="utf-8")
        self.check("git commit -F message", "deny", reason="allow_co_authored_by")

    def test_attribution_sees_numeric_refs_and_long_read_options(self):
        author = "Taylor Wood <taylor@example.test>"
        environment = {"GIT_AUTHOR_NAME": "Taylor Wood", "GIT_AUTHOR_EMAIL": "taylor@example.test",
                       "GIT_COMMITTER_EMAIL": "taylor@example.test", "GIT_CONFIG_NOSYSTEM": "1",
                       "GIT_CONFIG_GLOBAL": os.devnull, "CLAUDE_PLUGIN_OPTION_COMMIT_AUTHOR": author}

        def git(*args, committer="Taylor Wood"):
            return subprocess.run(["git", *args], cwd=self.work, env=dict(os.environ, GIT_COMMITTER_NAME=committer),
                                  input="", text=True, capture_output=True, check=True).stdout.strip()

        with patch.dict(os.environ, environment):
            git("init", "-q", "-b", "main")
            tree = git("mktree")
            bad = git("commit-tree", tree, "-m", "Different", committer="Sam River")
            git("update-ref", "refs/heads/42", bad)
            git("update-ref", "refs/heads/main", git("commit-tree", tree, "-m", "Local"))
            git("remote", "add", "origin", "https://example.test/team/sample.git")
            for reference, redirect in itertools.product(("42 ", "'42'", '"42"', r"\42", "4'2' ", "42\t"),
                                                         (">log", ">>log", ">|log", ">&log", "2>log")):
                self.check(f"git push origin {reference} {redirect}" if redirect == "2>log"
                           else f"git push origin {reference}{redirect}", "deny", reason=bad[:12])
            for read in ("branch --all", "branch --remotes", "branch --verbose", "branch --no-color",
                         "branch --list", "branch --all --verbose --no-color --list", "branch -arv",
                         "remote --verbose", "config --get remote.origin.url", "config get remote.origin.url"):
                self.check(f"git -C ../.. {read}", None)
                self.check(f"git {read} && git push origin HEAD", None)
                self.check(f"git {read} && git push origin 42", "deny", reason=bad[:12])
            for write in ("branch --force other HEAD", "branch --verbose new", "config set user.name other",
                          "config user.name other", "remote add other ./repo"):
                self.check(f"git {write} && git push origin HEAD", "deny", reason="commit_author")
