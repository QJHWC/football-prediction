import unittest
from sporttery_htft import LABELS, event_distribution, selection_patterns


class CompletePartitionRoundoffTests(unittest.TestCase):
    def test_complete_nine_has_no_phantom_other(self):
        q = dict.fromkeys(LABELS, (1 - 2e-16) / 9)
        model = event_distribution(q)
        self.assertEqual(model['remainder_probability'], 0)
        patterns = selection_patterns(model, [(0, dict(play='BQC', outcome=LABELS[0]))])
        self.assertAlmostEqual(sum(p for _, p in patterns), 1)

    def test_partial_partition_still_preserves_other(self):
        self.assertAlmostEqual(event_distribution({LABELS[0]: .3})['remainder_probability'], .7)
