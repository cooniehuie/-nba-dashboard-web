"""Regression tests for legacy and current All Player Props threshold columns."""
import unittest
import pandas as pd

from parlay_lab import _candidates, dual_model_eligible


class TestAllPropsLineHeaders(unittest.TestCase):
    def setUp(self):
        self.current = pd.DataFrame([
            {"Game":"BOS @ NYK","Player":"A. Example","Market":"Threes",
             "Model Projection":2.7,"Direction":"Over","Line":1.5,
             "Edge":1.2,"Simulated Over %":64.0,"Simulated Under %":36.0},
            {"Game":"BOS @ NYK","Player":"B. Example","Market":"Assists",
             "Model Projection":3.2,"Direction":"Under","Line":4.5,
             "Edge":-1.3,"Simulated Over %":42.0,"Simulated Under %":58.0},
        ])

    def test_current_line_header_parses(self):
        result = _candidates(self.current, reference_only=True)
        self.assertEqual(len(result), 2)
        self.assertEqual(result["Safe line"].tolist(), [1.5, 4.5])
        self.assertEqual(result["Sam projection"].tolist(), [2.7, 3.2])
        self.assertEqual(result["Line source"].tolist(), ["All Player Props · Line"] * 2)
        # No verified history is present, so Huie must remain unverified.
        self.assertTrue(result["Huie baseline"].isna().all())
        self.assertTrue(dual_model_eligible(result, minimum_recent_hits=None).empty)

    def test_legacy_reference_line_still_parses(self):
        legacy = self.current.rename(columns={"Line":"Reference line"})
        result = _candidates(legacy, reference_only=True)
        self.assertEqual(len(result), 2)
        self.assertTrue((result["Line source"] == "All Player Props · Reference line").all())

    def test_reference_line_precedes_line_if_both_present(self):
        both = self.current.assign(**{"Reference line":[2.5,5.5]})
        result = _candidates(both, reference_only=True)
        self.assertEqual(result["Safe line"].tolist(), [2.5, 5.5])

    def test_safe_lines_never_substitute_for_missing_reference(self):
        unsafe = self.current.drop(columns=["Line"]).assign(**{"Safer line":[1.0,2.0]})
        self.assertTrue(_candidates(unsafe, reference_only=True).empty)

    def test_independent_huie_is_required_even_if_sam_over(self):
        data = _candidates(self.current, reference_only=True)
        self.assertTrue(dual_model_eligible(data, minimum_recent_hits=None).empty)
        data.loc[data["Player"] == "A. Example", "Huie baseline"] = 2.2
        eligible = dual_model_eligible(data, minimum_recent_hits=None)
        self.assertEqual(eligible["Player"].tolist(), ["A. Example"])


if __name__ == "__main__":
    unittest.main()
