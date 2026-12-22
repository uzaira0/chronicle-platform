"""The updater and the server put release names in one order.

A Chronicle app names the oldest server release it works with in X-Chronicle-Min-Server-Release, and the
server (chronicle-server ServerRelease.kt) refuses the request when that release is newer than its own.
"Newer" has to mean what it means to `chronicle update`: version_key. Both read the same list of names."""

import json
import unittest
from pathlib import Path

from chronicle_ops.update import version_key

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / 'chronicle-server/src/test/resources/server-release-order.json').read_text())


class ReleaseOrderTests(unittest.TestCase):
    def test_names_ascend(self):
        names = VECTORS['ascending']
        self.assertGreater(len(names), 10)
        keys = [version_key(name) for name in names]
        for older in range(len(names)):
            for newer in range(older + 1, len(names)):
                self.assertLess(keys[older], keys[newer], (names[older], names[newer]))

    def test_a_leading_v_and_build_data_do_not_order(self):
        for left, right in VECTORS['same']:
            self.assertEqual(version_key(left), version_key(right), (left, right))

    def test_a_name_of_another_shape_has_no_place(self):
        for name in VECTORS['unordered']:
            with self.subTest(name=name), self.assertRaises(ValueError):
                version_key(name)


if __name__ == '__main__':
    unittest.main()
