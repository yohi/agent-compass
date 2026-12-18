import unittest

import knowledge_runtime_budget


class RuntimeBudgetTests(unittest.TestCase):
    def test_soft_cutoff_is_shared_with_remaining_hard_budget(self):
        now = [3000.0]
        budget = knowledge_runtime_budget.RuntimeBudget(
            5400.0, monotonic=lambda: now[0],
        )

        self.assertTrue(budget.can_start_inference())
        now[0] = 4200.0
        self.assertFalse(budget.can_start_inference())
        self.assertEqual(budget.hard_remaining(), 1200.0)
        self.assertTrue(budget.can_start_finalization(1200.0))

    def test_inference_requires_provider_spacing_and_receipt_budget(self):
        now = [3400.0]
        budget = knowledge_runtime_budget.RuntimeBudget(
            5400.0, monotonic=lambda: now[0],
        )

        self.assertTrue(budget.can_start_inference())
        now[0] = 3886.0
        self.assertFalse(budget.can_start_inference())

    def test_expired_budget_cannot_start_new_effects(self):
        budget = knowledge_runtime_budget.RuntimeBudget(
            5400.0, monotonic=lambda: 5400.0,
        )

        self.assertFalse(budget.can_start_inference())
        self.assertFalse(budget.can_start_finalization(1.0))


if __name__ == "__main__":
    unittest.main()
