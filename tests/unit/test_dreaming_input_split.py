import unittest

from app.scheduler.dreaming_input import split_for_dreaming


class SplitForDreamingTest(unittest.TestCase):
    def test_small_text_is_one_part(self):
        self.assertEqual(split_for_dreaming("a\nb\nc", 100), ["a\nb\nc"])

    def test_every_part_within_limit_and_nothing_lost(self):
        text = "\n".join(f"line {i} " + "x" * 40 for i in range(200))
        parts = split_for_dreaming(text, 1000)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertEqual("\n".join(parts), text)

    def test_overlong_single_line_is_cut(self):
        parts = split_for_dreaming("y" * 2500, 1000)
        self.assertEqual([len(p) for p in parts], [1000, 1000, 500])

    def test_bad_limit_fails_loudly(self):
        with self.assertRaises(ValueError):
            split_for_dreaming("a", 0)


if __name__ == "__main__":
    unittest.main()
