from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from analyze_goose_capture import compare, measure_stream


class TestTapCohort(unittest.TestCase):
    def test_rx_without_tx_is_reported_with_and_without_explicit_t2(self):
        sent = {"frame": [1200]}
        received = {"frame": [1210], "orphan": [1500]}
        for send_end in (None, 2000):
            row = compare(sent, received, 1000, 2000, 100, send_end=send_end)
            self.assertEqual((row["eligible"], row["receiver_without_source"]), (1, 1))

    def test_cohort_boundaries_and_receive_tail(self):
        sent = {"old": [980], "first": [1000], "last": [1499], "outside": [1500]}
        received = {"old": [1020], "first": [1070], "last": [1630], "outside": [1510]}
        row = compare(sent, received, 1000, 2000, 100, source_start=900, send_end=1500)
        self.assertEqual((row["eligible"], row["observed"], row["receiver_after_deadline"]), (2, 1, 1))
        self.assertEqual((row["receiver_before_selection"], row["receiver_after_selection"],
                          row["receiver_observed_after_t2"]), (1, 1, 1))
        self.assertEqual(row["receiver_without_source"], 0)

    def test_low_sequence_before_first_capture_is_reported_separately(self):
        first = ("goose-time", "1", "100")
        earlier = ("goose-time", "1", "99")
        row = compare({first: [1010]}, {first: [1020], earlier: [1200]}, 1000, 2000, 100)
        self.assertEqual((row["receiver_possible_pre_capture"], row["receiver_without_source"]), (1, 0))

    def test_ambiguous_candidates_do_not_contribute_to_delay_or_join_jitter(self):
        row = compare({"first": [1100], "ambiguous": [1200, 1250], "last": [1400]},
                      {"first": [1110], "ambiguous": [1220, 1270], "last": [1420]}, 1000, 2000, 100)
        self.assertEqual((row["source_frames"], row["ambiguous_source_frames"], row["eligible"]), (4, 2, 2))
        self.assertEqual((row["delay"]["samples"], row["jitter_abs"]["samples"]), (2, 0))

    def test_no_eligible_tx_ratios_are_undefined(self):
        window = dict(window_available=True, start_ns=1000, end_ns=2_000_000, capture_counters_clean=True)
        row = measure_stream({"tx": {}, "rx": {}}, "tx", "rx", window, 1)
        self.assertEqual(row["eligible"], 0)
        self.assertIsNone(row["delivery_ratio"])
        self.assertIsNone(row["delivery_observed_ratio"])
