"""Контуры: каждая существующая роль — ровно в одном контуре, новых ролей нет."""
from __future__ import annotations

import unittest

from brokers.mt5 import desk as D
from brokers.mt5.research import contours as C
from brokers.mt5.research.pipeline import ROLES


class Contours(unittest.TestCase):
    def test_every_role_in_exactly_one_contour(self):
        all_roles = set(ROLES) | set(D.CHAIN)
        mapped = [r for v in C.CONTOURS.values() for r in v["roles"]]
        self.assertEqual(len(mapped), len(set(mapped)))
        self.assertEqual(set(mapped), all_roles)
        self.assertEqual(len(C.CONTOURS), 5)

    def test_owner_view_has_contour(self):
        for r in D.CHAIN:
            self.assertIsNotNone(C.contour_of(r))


if __name__ == "__main__":
    unittest.main()
