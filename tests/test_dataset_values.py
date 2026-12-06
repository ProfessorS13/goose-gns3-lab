from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from verify_dataset_capture import dataset_values_equal


class DatasetValueTests(unittest.TestCase):
    def test_float32_rounding_on_both_sides(self):
        fields = [{"name": "val", "type": "FLOAT32"}]
        for published, received, equal in [
            (5.0, 5, True), (0.75, 0.75000001, True), ("0.75000001", 0.75, True),
            (0.75, 0.76, False), (0.75, True, False), (1.0, True, False),
            (float("nan"), float("nan"), False), ("1e999", "1e999", False),
        ]:
            with self.subTest(published=published, received=received):
                self.assertIs(dataset_values_equal({"val": published}, {"val": received}, fields), equal)

    def test_strict_wire_types(self):
        for kind, a, b, equal in [
            ("BOOLEAN", True, True, True), ("BOOLEAN", True, False, False), ("BOOLEAN", True, 1, False),
            ("INT32", -2147483648, -2147483648, True), ("INT32", 1, True, False),
            ("INT32", 1, 1.0, False), ("INT32", 2147483648, 2147483648, False),
            ("QUALITY", 8191, 8191, True), ("QUALITY", 0, "0", False), ("QUALITY", 8192, 8192, False),
            ("UTC_TIME", "ABCDEF0123456789", "abcdef0123456789", True),
            ("UTC_TIME", "0000000000000001", "0000000000000010", False),
            ("UTC_TIME", "0000000000000001", 1, False), ("UTC_TIME", "00", "00", False),
        ]:
            with self.subTest(kind=kind, a=a, b=b):
                self.assertIs(dataset_values_equal([a], [b], [{"name": "field", "type": kind}]), equal)

    def test_named_telemetry_and_wire_samples_require_exact_field_membership(self):
        fields = [{"name": "value", "type": "FLOAT32"}, {"name": "quality", "type": "QUALITY"}]
        self.assertTrue(dataset_values_equal([0.75, 0], {"quality": 0, "value": 0.75000001}, fields))
        for invalid in ({"value": 0.75}, {"value": 0.75, "quality": 0, "extra": 0}, [], None):
            with self.subTest(invalid=invalid):
                self.assertFalse(dataset_values_equal([0.75, 0], invalid, fields))
