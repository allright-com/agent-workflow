"""Compare repository decisions with the shell selected by Claude Code."""
import json
import os
import shlex
import subprocess
import sys
from unittest import mock

from tests.plugin import test_repository_environment as environments
from tests.plugin.shell_helpers import child_environment, native_argv

from agent_workflow.hooks.handlers import outbound


class NativeShellTest(environments.RepositoryFixture):
    def test_literal_repositories_match_the_selected_shell(self):
        observer = shlex.join([sys.executable, "-B", "-I", "-c",
                               'import json,os; print(json.dumps(os.environ.get("GH_REPO")))'])
        cases = (("", None, None),
                 ("GH_REPO=example/owned ", None, "example/owned"),
                 ("export GH_REPO=example/other; ", None, "example/other"),
                 ("unset GH_REPO; ", "example/owned", None),
                 ("env -u GH_REPO ", "example/owned", None),
                 ("env GH_REPO=example/owned ", None, "example/owned"),
                 ("{ export GH_REPO=example/other; }; ", None, "example/other"),
                 ("(export GH_REPO=example/owned); ", "example/other", "example/other"),
                 (": | ", "example/other", "example/other"))
        for prefix, inherited, expected in cases:
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("GH_REPO", None)
                if inherited is not None:
                    os.environ["GH_REPO"] = inherited
                rows = [row for row in outbound.scoped_commands(prefix + "gh issue comment 1 --body-file body.md",
                                                                self.work) if row[0][0] == "gh"]
                self.assertEqual(rows[0][2], expected or "")
                for role in ("executor", "researcher", "manager"):
                    self.assert_repository(prefix + "gh issue comment 1 --body-file body.md",
                                           expected or "example/other", role)
            with self.subTest(phase="live selected shell", prefix=prefix):
                command = native_argv(self)
                process = subprocess.run(command + [prefix + observer], cwd=self.work,
                                         env=child_environment(self.tmp, inherited),
                                         text=True, capture_output=True, timeout=10)
                self.assertEqual((process.returncode, process.stderr), (0, ""))
                self.assertEqual(json.loads(process.stdout), expected)
