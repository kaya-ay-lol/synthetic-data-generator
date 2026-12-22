import unittest

import numpy as np
import pandas as pd

from generator import fit_copula, generate_copula, generate_independent, generate_keys


class GeneratorTests(unittest.TestCase):
    def test_same_seed_repeats_sample(self):
        def sample():
            return generate_independent(["price"], 100, np.random.default_rng(42))["price"]

        np.testing.assert_array_equal(sample(), sample())

    def test_independent_columns(self):
        sample = generate_independent(["x", "y"], 5000, np.random.default_rng(42))
        self.assertLess(abs(np.corrcoef(sample["x"], sample["y"])[0, 1]), 0.05)

    def test_copula_preserves_monotonic_order(self):
        data = pd.DataFrame({"x": range(100), "y": range(100, 0, -1)})
        model = fit_copula(data, ["x", "y"])
        sample = generate_copula(model, 500, np.random.default_rng(42))
        self.assertLess(np.corrcoef(sample["x"], sample["y"])[0, 1], -0.99)

    def test_constant_and_empty_columns(self):
        data = pd.DataFrame({"rating": [5, 5, 5], "empty": [None] * 3})
        model = fit_copula(data, ["rating", "empty"])
        self.assertEqual(generate_copula(model, 10, np.random.default_rng(42)), {})

    def test_keys_with_gaps(self):
        keys = [1, 9, 27]
        sample = generate_keys(keys, 200, np.random.default_rng(42))
        self.assertEqual(set(sample), set(keys))

    def test_missing_parent(self):
        with self.assertRaises(ValueError):
            generate_keys([], 5, np.random.default_rng(42))


if __name__ == "__main__":
    unittest.main()
