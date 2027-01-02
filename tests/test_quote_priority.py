import unittest
from unittest import mock

import pawed_quote_tr as qt
import vidsum_articles as va


class QuotePriority(unittest.TestCase):
    def test_profile_quotes_go_after_writing_and_before_other_work(self):
        self.assertLess(va._http_rank("article"), va._http_rank("people-quote-tr"))
        for other in ("reels", "translate", "headline", None):
            self.assertLess(va._http_rank("people-quote-tr"), va._http_rank(other))

    def test_a_saved_batch_is_logged(self):
        qt.WAITING.clear()
        k = qt._key("fr", "hello", "Jane Su, host")
        qt.WAITING[k] = ("fr", "hello", "Jane Su, host")
        lines = []
        with mock.patch.object(qt, "save"), mock.patch.object(qt, "load", return_value={}), mock.patch.object(va, "log", lines.append):
            qt.translate_waiting(lambda prompt: {"items": [{"id": k, "q": "salut", "who": "Jane Su, animatrice"}]})
        self.assertEqual(lines, ["people quote translation: saved 1 of 1 (fr), 0 waiting"])


if __name__ == "__main__":
    unittest.main()
