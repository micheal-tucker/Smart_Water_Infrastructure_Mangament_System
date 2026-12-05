import unittest

import main


class RepositoryValidationTests(unittest.TestCase):
    def test_tank_volume_accepts_finite_in_range_values(self):
        self.assertEqual(main.validate_tank_volume("25000", "1200.5"), (25000.0, 1200.5))

    def test_tank_volume_rejects_non_finite_and_out_of_range_values(self):
        for capacity, level in (("nan", "10"), ("100", "inf"), ("100", "101"), ("0", "0"), ("bad", "1")):
            with self.subTest(capacity=capacity, level=level), self.assertRaises(ValueError):
                main.validate_tank_volume(capacity, level)

    def test_demo_repository_rejects_invalid_tank_volume(self):
        repository = main.DemoRepository()
        tank = main.WaterTank(1, "TNK-001", "Brookside", float("nan"), 10, 0, "Open", "Normal")

        with self.assertRaisesRegex(ValueError, "finite"):
            repository.save_tank(tank)

        self.assertEqual(repository.tanks()[0].capacity, 25000)

    def test_production_mode_requires_database_configuration(self):
        self.assertFalse(main.resolve_demo_mode("production", True))
        with self.assertRaisesRegex(ValueError, "requires PostgreSQL"):
            main.resolve_demo_mode("production", False)

    def test_demo_mode_is_explicit_and_legacy_default_is_preserved(self):
        self.assertTrue(main.resolve_demo_mode("demo", False))
        self.assertFalse(main.resolve_demo_mode("", True))
        self.assertTrue(main.resolve_demo_mode("", False))

    def test_unknown_application_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "SWIMS_MODE"):
            main.resolve_demo_mode("test", True)


if __name__ == "__main__":
    unittest.main()
