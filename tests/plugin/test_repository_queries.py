"""Keep builtin queries and shell redirections separate from variable writes."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from unittest import mock

from tests.plugin import test_repository_variable_names as names
from tests.plugin.shell_helpers import bash_argv, child_environment
from agent_workflow.hooks.handlers import outbound


REDIRECTIONS = (
    ' >/dev/null', ' > query.txt', '>query.txt', ' >> query.txt', '>>query.txt',
    ' < body.md', '<body.md', ' 2> query.txt', '2>query.txt', ' 2>>query.txt',
    ' &> query.txt', ' &>>query.txt', ' >|query.txt', ' 1>&2', ' 0<&0',
    ' <>query.txt', ' > "query result.txt"', ' >"$output"',
    ' >query.txt 2>&1 <body.md',
)
READ_OPTIONS = ('-p', '-pp', '-p --', '-p -g', '-gp', '-pg', '-p -f', '-Fp')


class BuiltinRepositoryQueryTest(names.environments.RepositoryFixture):
    def setUp(self):
        super().setUp()
        config = self.work / '.git/config'
        config.write_text(config.read_text(encoding='utf-8').replace('example/other', 'example/owned'), encoding='utf-8')
        self.gh = 'gh issue comment 47 --body-file body.md'
        os.environ['GH_REPO'] = 'example/owned'

    assert_unknown = names.RepositoryVariableNamesTest.assert_unknown
    assert_owned = names.RepositoryVariableNamesTest.assert_owned

    def test_literal_query_redirects_do_not_change_repository_selection(self):
        for program in ('declare', 'typeset', 'export'):
            for redirect in REDIRECTIONS:
                self.assert_owned('output=query.txt; ' + program + ' -p PATH' + redirect + '; ' + self.gh)

    def test_redirections_before_and_between_builtin_arguments_are_not_operands(self):
        for program in ('declare', 'typeset', 'export', 'readonly'):
            for command in ('>query.txt ' + program + ' -p PATH; ',
                            program + ' >query.txt -p PATH; ',
                            'command -p >query.txt builtin ' + program + ' -p PATH; ',
                            program + ' -p 2>&1 PATH >query.txt; '):
                self.assert_owned(command + self.gh)

    def test_literal_variable_writes_ignore_only_their_redirections(self):
        for program in ('declare', 'typeset', 'export', 'readonly'):
            for redirect in REDIRECTIONS:
                self.assert_owned('output=query.txt; ' + program + ' out=text' + redirect + '; ' + self.gh)

    def test_computed_names_in_print_queries_are_read_only(self):
        for program in ('declare', 'typeset'):
            for options in READ_OPTIONS:
                for target in ('"$key"', '"${key}"', '"$(printf %s PATH)"', '`printf %s PATH`'):
                    for wrapper in ('', 'command -p ', 'builtin ', 'LOCAL=1 command -p builtin '):
                        self.assert_owned('key=PATH; ' + wrapper + program + ' ' + options + ' ' + target + '; ' + self.gh)

    def test_computed_queries_with_redirects_preserve_the_repository(self):
        for program in ('declare', 'typeset'):
            for redirect in REDIRECTIONS:
                self.assert_owned('key=PATH; output=query.txt; ' + program + ' -p "$key"' + redirect + '; ' + self.gh)

    def test_read_only_queries_do_not_create_an_exemption_for_a_foreign_recipient(self):
        for program in ('declare', 'typeset', 'export'):
            operand = 'PATH' if program == 'export' else '"$key"'
            command = 'key=PATH; ' + program + ' -p ' + operand + ' >query.txt; ' + self.gh
            with mock.patch.dict(os.environ, {'GH_REPO': 'second/target'}):
                for role in ('executor', 'researcher', 'manager'):
                    with self.subTest(program=program, role=role):
                        self.assert_repository(command, 'second/target', role, exempt=False)
            with mock.patch.dict(os.environ, {'CLAUDE_PLUGIN_OPTION_OWN_REPOS': ''}):
                for role in ('executor', 'researcher', 'manager'):
                    with self.subTest(program=program, role=role):
                        self.assert_repository(command, 'example/owned', role, exempt=False)

    def test_writing_options_and_computed_export_still_require_a_literal_recipient(self):
        for program in ('declare', 'typeset'):
            for options in ('', '-x', '-n', '-p -x', '-xp', '-p -n', '-np', '-p -r', '-ip', '-p +x'):
                for redirect in ('', ' >query.txt', ' &>query.txt'):
                    self.assert_unknown('key=GH_; key=${key}REPO; ' + program + ' ' + options +
                                        ' "$key"' + redirect + '; ' + self.gh)
        for program in ('export', 'readonly', 'local', 'unset'):
            self.assert_unknown('key=PATH; ' + program + ' -p "$key" >query.txt; ' + self.gh)

    def test_redirects_do_not_hide_computed_writer_operands(self):
        for program in ('declare', 'typeset', 'export', 'readonly'):
            for command in ('>query.txt ' + program + ' "$key=second/target"; ',
                            program + ' >query.txt "$key=second/target"; ',
                            program + ' "$key=second/target" &>query.txt; ',
                            program + ' ">" "$key=second/target"; ',
                            program + ' "2>" "$key=second/target"; '):
                self.assert_unknown('key=GH_; key=${key}REPO; ' + command + self.gh)

    def test_explicit_recipients_remain_reviewable_after_a_redirected_writer(self):
        for program in ('declare', 'typeset', 'export'):
            command = 'key=GH_; key=${key}REPO; ' + program + ' -x "$key=second/target" >query.txt; ' + self.gh
            for repository in ('example/owned', 'second/target'):
                for role in ('executor', 'researcher', 'manager'):
                    with self.subTest(program=program, repository=repository, role=role):
                        self.assert_repository(command + ' -R ' + repository, repository, role, exempt=False)

    def test_repository_text_in_redirection_paths_keeps_the_existing_unknown_rule(self):
        for program in ('declare', 'typeset', 'export'):
            self.assert_unknown(program + ' -p PATH >GH_REPO; ' + self.gh)

    def test_query_substitutions_still_inspect_nested_publications(self):
        for program in ('declare', 'typeset'):
            for role in ('executor', 'researcher', 'manager'):
                command = program + ' -p "$(' + self.gh + ' -R second/target)"; ' + self.gh
                with self.subTest(program=program, role=role):
                    self.assert_repository(command, 'second/target', role, exempt=False)

    def test_standalone_queries_and_writers_do_not_refuse(self):
        for command in ('declare -p PATH >query.txt', 'key=PATH; typeset -p "$key"',
                        'key=PATH; export -p "$key" >query.txt', 'read -r "$key" <<< text'):
            self.assert_owned(command)

    def test_real_shell_queries_preserve_the_child_environment_and_write_redirected_output(self):
        observer = shlex.join([sys.executable, '-B', '-I', '-c',
                               'import json,os; print(json.dumps({"repository":os.environ.get("GH_REPO"),'
                               '"value":os.environ.get("value")}))'])
        for program in ('declare', 'typeset', 'export'):
            command = 'value=text; key=value; ' + program + ' -p "$key" >query.txt; ' + observer
            model_command = command.rsplit(observer, 1)[0] + self.gh
            if program == 'export':
                self.assert_unknown(model_command)
            else:
                self.assert_owned(model_command)
            with self.subTest(phase='live Bash', program=program):
                result = subprocess.run(bash_argv(self) + [command], cwd=self.work,
                                        env=child_environment(self.tmp, 'example/owned'),
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                self.assertEqual(json.loads(result.stdout), {'repository': 'example/owned',
                                                            'value': 'text' if program == 'export' else None})
                self.assertEqual((self.work / 'query.txt').read_text(), 'declare -- value="text"\n' if program != 'export'
                                 else '')
