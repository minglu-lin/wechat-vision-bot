"""Exercise the production text cleaner without provisioning any provider."""
from pathlib import Path
import sys
import unittest


class CleanupTest(unittest.TestCase):
    def test_clean(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
        from bot_daemon import clean_bot_reply
        self.assertEqual(clean_bot_reply(""), "")
        self.assertIn("结论", clean_bot_reply("**结论**"))
        self.assertNotIn("**", clean_bot_reply("**结论**"))
        self.assertNotIn("web_search", clean_bot_reply('正文 $web_search{"query":"x"}'))


if __name__ == "__main__":
    unittest.main()
