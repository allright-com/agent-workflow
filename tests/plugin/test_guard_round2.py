"""Second audit doctor regressions; shell inputs now live in the reference matrix."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from unittest import mock

from tests.plugin.helpers import ROOT, IsolatedTestCase
from tests.plugin import test_guard_regressions as first_round

from agent_workflow.commands import doctor


class DoctorRoundTwoTest(IsolatedTestCase):
    def test_n08_unknown_main_checkout_or_ownership_is_unverified(self):
        root = self.make_topic()
        (root / ".git").write_text("gitdir: /synthetic/main/.git/worktrees/test\n", encoding="utf-8")
        (root / ".claude").mkdir()
        (root / ".claude/settings.local.json").write_text('{"disableAllHooks":true}', encoding="utf-8")
        managed = self.tmp / "managed"
        managed.mkdir()
        user = self.tmp / "user.json"
        user.write_text("{}", encoding="utf-8")
        previous = Path.cwd()
        try:
            os.chdir(root)
            self.assertEqual(doctor.check_policy(managed, user)[0].state, doctor.UNVERIFIED)
            (root / ".git").unlink()
            (root / ".git").mkdir()
            (root / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            original = Path.stat

            def inaccessible(path, *args, **kwargs):
                if path == root / ".git":
                    raise PermissionError("synthetic unreadable ownership")
                return original(path, *args, **kwargs)

            with mock.patch.object(Path, "stat", inaccessible):
                self.assertEqual(doctor.check_policy(managed, user)[0].state, doctor.UNVERIFIED)
        finally:
            os.chdir(previous)

    def test_n08_shared_primary_cwd_and_local_git_root_have_separate_priority(self):
        root = self.make_topic()
        (root / ".git").mkdir()
        (root / ".git/HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        cwd = root / "subdir"
        cwd.mkdir()
        for path in (root, cwd):
            (path / ".claude").mkdir()
        managed = self.tmp / "managed"
        managed.mkdir()
        user = self.tmp / "user.json"
        user.write_text("{}", encoding="utf-8")
        for parent, shared, old_local, local, expected in (
                (False, True, {}, {}, doctor.UNSUPPORTED),
                (True, False, {}, {}, doctor.SUPPORTED),
                (False, True, {"disableAllHooks": False}, {}, doctor.SUPPORTED),
                (False, False, {"disableAllHooks": False}, {"disableAllHooks": True}, doctor.UNSUPPORTED)):
            for path, data in ((root / ".claude/settings.json", {"disableAllHooks": parent}),
                               (cwd / ".claude/settings.json", {"disableAllHooks": shared}),
                               (cwd / ".claude/settings.local.json", old_local),
                               (root / ".claude/settings.local.json", local)):
                path.write_text(json.dumps(data), encoding="utf-8")
            previous = Path.cwd()
            try:
                os.chdir(cwd)
                with mock.patch.object(doctor.sys, "platform", "linux"):
                    self.assertEqual(doctor.check_policy(managed, user)[0].state, expected)
            finally:
                os.chdir(previous)

    def test_n09_all_consumed_events_require_coordinator_registration(self):
        valid = json.loads((ROOT / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        fixture = first_round.DoctorRegressionTest(methodName="test_f13_hook_registration_requires_executable_coordinator_calls")
        fixture.tmp = self.tmp
        self.assertEqual(fixture.hook_check(valid).state, doctor.SUPPORTED)
        for event in ("PostToolUse", "PostToolUseFailure", "SessionEnd", "Notification", "StopFailure"):
            for action in ("missing", "empty", "wrong-target"):
                mutant = copy.deepcopy(valid)
                if action == "missing":
                    del mutant[event]
                elif action == "empty":
                    mutant[event] = []
                else:
                    mutant[event][0]["hooks"][0]["args"][1] = "missing.py"
                with self.subTest(event=event, action=action):
                    self.assertEqual(fixture.hook_check(mutant).state, doctor.UNSUPPORTED)
