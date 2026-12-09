import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from live_jobs import Jobs, STATIONARY_UNSUPPORTED, plan
from scenario_traffic import TARGETS


class StationaryScopeTests(unittest.TestCase):
    def test_registered_profiles_accept_stationary_levels(self):
        for project in TARGETS:
            panel = SimpleNamespace(args=SimpleNamespace(project=project))
            for level in (0, 30, 60, 85, 95):
                with self.subTest(project=project, level=level):
                    planned = plan(panel, {"mode": "stationary", "levels": [level]})
                    self.assertEqual(planned["topologies"], [TARGETS[project][0]])
                    self.assertEqual(planned["levels"], [level])

    def test_unsupported_project_rejects_all_stationary_levels_before_admission(self):
        panel = Mock()
        panel.args.project = "aaaaaaaa-0000-4000-8000-000000000001"
        panel.controller.side_effect = [{"status": "opened"}, [{"node_type": "docker", "status": "started"}]]
        jobs = Jobs({})
        with patch.object(jobs, "lock_state", return_value={"blocked": False}), patch.object(jobs, "admission_check") as admission:
            observed = jobs.preflight(panel)
            self.assertTrue(observed["event_ready"])
            self.assertFalse(observed["ready"])
            self.assertEqual(observed["stationary_reason"], STATIONARY_UNSUPPORTED)
            for level in (0, 30, 60, 85, 95):
                request = {"mode": "stationary", "levels": [level]}
                for function in (plan, jobs.start):
                    with self.subTest(level=level, name=function.__name__), self.assertRaisesRegex(ValueError, "c05a041c.*star и cascade"):
                        function(panel, request)
            admission.assert_not_called()
