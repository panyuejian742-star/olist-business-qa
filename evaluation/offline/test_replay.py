"""Check query contracts independently of the Node/PostgreSQL dependency."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from replay import cases, compile_case, matches, read_source, stable_inputs


class Contracts(unittest.TestCase):
    def test_known_cases_and_followups(self):
        by_key = {entry["key"]: entry for entry in cases()}
        self.assertEqual(len(by_key), 40)
        self.assertEqual(len([c for c in by_key.values() if "reason" in c]), 7)
        self.assertEqual(by_key["I03"]["history"],
                         [by_key[k]["question"] for k in ("I01", "I02")])
        self.assertEqual(by_key["C01"]["reference_rows"], [[56776.63]])
        self.assertEqual(by_key["C02"]["reference_rows"], [[155175.69]])
        self.assertEqual(by_key["C01"]["first_count"], 156)
        self.assertEqual(by_key["C02"]["first_count"], 2218)
        self.assertEqual(by_key["C01"]["history"], ["2017年10月MG州订单支付总额超过160BRL的已送达订单数是多少？"])
        self.assertIn("sql", compile_case(by_key["E13"]))
        self.assertIn("refusal", compile_case(by_key["U01"]))

    def test_exact_shape_null_order_and_rounding(self):
        self.assertTrue(matches([["SP","159.9900",1]], [["SP",159.99,1]], ["text","money","count"]))
        self.assertTrue(matches([[1/3]], [["0.3333333333333333"]], ["ratio"]))
        for actual in ([], [[0, 8]], [[None]], [[False]], [[0],[0]], [["0.001"]]):
            self.assertFalse(matches(actual, [[0]], ["money"]))
        self.assertFalse(matches([["RJ"],["SP"]], [["SP"],["RJ"]], ["text"]))
        self.assertFalse(matches([[7,8]], [[8,7]], ["count","count"]))
        self.assertFalse(matches([["1.0000001"]], [[1]], ["ratio"]))

    def test_missing_or_inconsistent_data_cannot_pass(self):
        with TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):
                read_source(Path(d))
            (Path(d)/"olist_customers_dataset.csv").write_text("empty")
            with self.assertRaises(ValueError):
                read_source(Path(d))

    def test_reject_mixed_revisions(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "source"
            path.write_bytes(b"before")
            before = stable_inputs([path], Path(d))
            path.write_bytes(b"after")
            with self.assertRaises(RuntimeError):
                stable_inputs([path], Path(d), before)


if __name__ == "__main__":
    unittest.main()
