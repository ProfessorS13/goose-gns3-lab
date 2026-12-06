import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from threading import Lock
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import stand_console
from lab_metrics import PortLoadWindow
from live_monitor import READ_STATES, tal_status


class SupervisionTests(unittest.TestCase):
    def test_expiry_is_classified_at_the_observed_log_cutoff(self):
        self.assertEqual(tal_status((500, 1000), 1499), ("active", 999))
        self.assertEqual(tal_status((500, 1000), 1500), ("expired", 1000))
        self.assertEqual(tal_status((500, 1000), 1501), ("expired", 1001))
        self.assertEqual(tal_status(None, 1500), ("waiting", None))
        self.assertEqual(tal_status((0, 0), 1500), ("expired", None))
        self.assertEqual(tal_status((1501, 1000), 1500), ("waiting", None))

    def test_timed_snapshot_retains_only_complete_records_and_the_legacy_shape(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "device.log"
            accepted = "event=RX_FRAME_ACCEPTED stream=s detail=tal_ms=900"
            path.write_bytes((accepted+"\nevent=SUBSCRIPTION_EXPIRED stream=s detail=incomplete").encode())
            command = [sys.executable, "-c", READ_STATES, str(path)]
            self.assertEqual(json.loads(subprocess.check_output(command)), [accepted])
            observed, records = json.loads(subprocess.check_output([*command, "--timed"]))
            self.assertGreater(observed, 0)
            self.assertEqual(records, [accepted])


class PortLoadTests(unittest.TestCase):
    def test_l1_uses_actual_intervals_includes_24_bytes_and_has_rolling_windows(self):
        series = PortLoadWindow()
        for i in range(12):
            # Start a one-frame burst only in the last interval and allow 2 ms jitter.
            at = i * series.period_ns + (2_000_000 if i == 11 else 0)
            series.add(at, 1, 1500 if i == 11 else 0, int(i == 11))
        rates = series.rates()
        for key, elapsed in (("100ms",102_000_000),("1s",1_002_000_000),("mean",1_102_000_000)):
            self.assertEqual(rates[key]["interval_ns"], elapsed)
            self.assertEqual(rates[key]["tx_packets"], 1)
            self.assertAlmostEqual(rates[key]["bps"], (1500+24)*8e9/elapsed)

    def test_l1_reset_on_counter_wrap_port_recreation_pause_and_clock_jump(self):
        for third in [(200_000_000,2,500,50), (200_000_000,1,1,50),
                      (200_000_000,1,500,1), (500_000_000,1,500,50), (99_000_000,1,500,50)]:
            with self.subTest(third=third):
                s=PortLoadWindow()
                s.add(0,1,100,10)
                s.add(100_000_000,1,100,10)
                self.assertEqual(s.rates()["100ms"]["bps"],0)
                self.assertNotIn("1s",s.rates())
                s.add(*third)
                self.assertEqual(s.rates(),{})

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux flock")
    def test_background_sampler_stops_before_sysfs_while_exclusive_or_scenario_active(self):
        import fcntl
        import time
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "measurement.lock"
            sampler = stand_console.PortLoadSampler()
            status = Mock(return_value=None)
            panel = SimpleNamespace(scenario_runs=SimpleNamespace(status=status, console_poll_lock=Lock()))
            with path.open("a") as owner, patch.object(stand_console,"LEASE",path), patch.object(sampler,"_read") as read:
                for exclusive in [True, False]:
                    if exclusive:
                        fcntl.flock(owner, fcntl.LOCK_EX)
                    else:
                        fcntl.flock(owner, fcntl.LOCK_UN)
                        status.return_value={"status":"running"}
                    sampler.until=time.monotonic()+1
                    sampler.windows={"old":PortLoadWindow()}
                    sampler._run(panel,{"completed"})
                    read.assert_not_called()
                    self.assertEqual(sampler.windows,{})
                    self.assertEqual(sampler.until,0)
