import unittest


class CountTests(unittest.TestCase):
    def test_one(self):
        self.assertEqual(1, 1)

    def test_two(self):
        self.assertEqual(2, 2)

    def test_three(self):
        self.assertEqual(3, 3)

    def test_counts(self):
        self.assertEqual(len('abc'), 3)
