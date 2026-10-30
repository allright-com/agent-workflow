"""Keep role boundaries when the OS spells a temporary path through an alias."""
import os
from unittest import mock

from tests.plugin.helpers import IsolatedTestCase
from tests.plugin.test_boundaries import bash, edit

from agent_workflow import paths
from agent_workflow.hooks import coordinator
from agent_workflow.hooks.handlers import write_scope


class PathAliasTest(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        physical = self.tmp / "physical"
        physical.mkdir()
        alias = self.tmp / "alias"
        alias.symlink_to(physical, target_is_directory=True)
        self.topic = self.make_topic(name="physical/topic", task="report-3")
        self.alias_topic = alias / "topic"
        self.work = self.topic / "work/report-3"
        self.work.mkdir(parents=True)
        (self.work / "escape").symlink_to(self.topic / "shared.md")

    def test_write_decisions_match_through_both_spellings_of_the_topic(self):
        cases = (("executor", "work/report-3/file.md", None),
                 ("researcher", "work/report-3/file.md", None),
                 ("executor", "shared.md", "deny"),
                 ("researcher", "shared.md", "deny"),
                 ("executor", "work/other-2/file.md", "deny"),
                 ("executor", "records/report-3/delivery.md", None),
                 ("executor", "records/other-2/delivery.md", "deny"),
                 ("executor", "work/report-3/escape", "deny"),
                 ("manager", "shared.md", None),
                 ("manager", "work/report-3/file.md", "deny"))
        for boundary in (self.topic, self.alias_topic):
            for spelling in (self.topic, self.alias_topic):
                for role, relative, expected in cases:
                    self.set_role(role, boundary, "report-3")
                    target = spelling / relative
                    for event in (edit(target, spelling), bash("printf x > '" + str(target) + "'", spelling)):
                        with self.subTest(boundary=boundary, target=target, role=role, tool=event["tool_name"]):
                            answer = write_scope.handle(event, coordinator.Context({}))
                            self.assertEqual(answer and answer["decision"], expected)

    def test_a_link_outside_the_boundary_does_not_become_a_literal_member(self):
        outside = self.tmp / "outside"
        outside.symlink_to(self.work / "file.md")
        self.assertFalse(write_scope.within(outside, self.work))

    def test_aliases_do_not_hide_a_neighbor_with_the_same_name_prefix(self):
        neighbor = self.alias_topic / "work/report-30/file.md"
        self.assertFalse(write_scope.within(neighbor, self.work))

    def test_temporary_roots_include_both_spellings_without_erasing_topic_boundaries(self):
        alias = self.alias_topic.parent
        with mock.patch.dict(os.environ, {"TMPDIR": str(alias)}):
            roots = paths.temp_roots()
        self.assertIn(str(alias), roots)
        self.assertIn(str(alias.resolve()), roots)
        self.set_role("executor", self.topic, "report-3")
        with mock.patch.object(paths, "temp_roots", return_value=roots):
            for spelling in (self.topic, self.alias_topic):
                self.assertEqual(write_scope.handle(edit(spelling / "shared.md", spelling),
                                                   coordinator.Context({}))["decision"], "deny")

    def test_aliases_into_the_topic_cannot_claim_the_temporary_directory_exemption(self):
        topic_link = self.tmp / "topic-shortcut"
        topic_link.symlink_to(self.topic, target_is_directory=True)
        work_link = self.tmp / "work-shortcut"
        work_link.symlink_to(self.topic / "work", target_is_directory=True)
        file_link = self.tmp / "shared-shortcut"
        file_link.symlink_to(self.topic / "shared.md")
        for role, target, expected in (
                ("executor", topic_link / "shared.md", "deny"),
                ("researcher", topic_link / "shared.md", "deny"),
                ("executor", file_link, "deny"),
                ("executor", work_link / "other-2/file.md", "deny"),
                ("executor", work_link / "report-3/file.md", None),
                ("manager", topic_link / "work/report-3/file.md", "deny"),
                ("manager", work_link / "report-3/file.md", "deny"),
                ("manager", topic_link / "shared.md", "ask")):
            self.set_role(role, self.topic, "report-3")
            for event in (edit(target, self.topic), bash("printf x > '" + str(target) + "'", self.topic)):
                with self.subTest(role=role, target=target, tool=event["tool_name"]):
                    answer = write_scope.handle(event, coordinator.Context({}))
                    self.assertEqual(answer and answer["decision"], expected)
