from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from goose_timing import tt6_delivery


class TestGooseTT6(unittest.TestCase):
    def setUp(self):
        common = dict(st=7, filename="device.log", line=1)
        self.action = dict(common, event="TIMED_ACTION", status="applied", step="1", revision=6,
                           apply_before_ns=10_000_000, apply_after_ns=10_000_100)
        self.tx = dict(common, event="PUBLISH_ATTEMPT", revision=6, sq=1, rc=0,
                       send_before_ns=11_000_000, send_after_ns=11_000_100)
        self.rx = dict(common, event="RX_FRAME_ACCEPTED", sq=1, socket_read_ns=12_999_700,
                       callback_ns=12_999_800, accept_before_ns=12_999_900, accept_after_ns=13_000_000)

    def measure(self, accepted, *, end=20_000_000, selection=None):
        return tt6_delivery([self.action, self.tx], accepted, (0, 0), (1, end), selection)

    def test_first_accepted_retransmission_after_t2_at_exact_threshold(self):
        result = self.measure([self.rx, dict(self.rx, accept_after_ns=17_000_000)],
                              selection=(9_000_000, 12_000_000))
        self.assertEqual((result["changes"], result["on_time"], result["status"]), (1, 1, "passed"))
        self.assertEqual(result["records"][0]["sq_num"], 1)

    def test_straddled_threshold_is_unverified(self):
        result = self.measure([dict(self.rx, accept_after_ns=13_000_001)])
        self.assertEqual((result["unverified"], result["status"]), (1, "unverified"))

    def test_late_and_unobserved_have_distinct_verdicts(self):
        late = self.measure([dict(self.rx, accept_before_ns=13_000_101, accept_after_ns=13_000_201)])
        missing = self.measure([dict(self.rx, st=6, accept_after_ns=14_000_000)])
        short = self.measure([dict(self.rx, st=6)], end=12_000_000)
        self.assertEqual((late["late"], late["status"]), (1, "failed"))
        self.assertEqual((missing["not_observed"], missing["status"]), (1, "failed"))
        self.assertEqual((short["unverified"], short["status"]), (1, "unverified"))

    def test_missing_tx_and_missing_receiver_evidence_are_unverified(self):
        without_tx = tt6_delivery([self.action], [], (0, 0), (1, 20_000_000))
        without_rx = self.measure([])
        short_rx_log = self.measure([dict(self.rx, st=6)])
        for result, reason in ((without_tx, "no_confirmed_tx"), (without_rx, "no_rx_evidence"),
                               (short_rx_log, "insufficient_rx_follow_up")):
            self.assertEqual((result["status"], result["not_observed"]), ("unverified", 0))
            self.assertEqual(result["records"][0]["reason"], reason)

    def test_no_op_is_excluded(self):
        self.action["status"] = "no_change"
        result = self.measure([self.rx])
        self.assertEqual((result["changes"], result["status"]), (0, "unverified"))
