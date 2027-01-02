import unittest

import helpers  # noqa: F401
import pawed_people_backfill as bf


def p(*roles):
    return {"apps": [{"role": r} for r in roles]}


class Counts(unittest.TestCase):
    def test_each_person_counts_once_in_their_bucket_and_in_every_role_they_held(self):
        got = bf.role_counts({"a": p("creator"), "b": p("creator", "guest", "guest"), "c": p("mentioned"), "d": p("guest", "mentioned"),
                              "e": p("creator", "guest", "mentioned")})
        self.assertEqual((got["ever creator"], got["ever guest"], got["ever mentioned"]), (3, 3, 3))
        self.assertEqual({k: v for k, v in got.items() if not k.startswith("ever")},
                         {"creator only": 1, "guest only": 0, "mentioned only": 1, "creator + guest": 1, "creator + mentioned": 0,
                          "guest + mentioned": 1, "creator + guest + mentioned": 1})


if __name__ == "__main__":
    unittest.main()
