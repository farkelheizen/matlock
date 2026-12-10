from __future__ import annotations

import unittest

from matlock_auth import BoundedTTLCache


class _Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class BoundedTTLCacheTests(unittest.TestCase):
    def test_cache_expires_entries_and_evicts_least_recently_used(self) -> None:
        clock = _Clock()
        cache: BoundedTTLCache[str, str] = BoundedTTLCache(2, clock)
        cache.put("one", "first", 10)
        cache.put("two", "second", 10)
        self.assertEqual(cache.get("one"), "first")
        cache.put("three", "third", 10)
        self.assertIsNone(cache.get("two"))
        clock.value = 9
        self.assertEqual(cache.get("three"), "third")
        clock.value = 10
        self.assertIsNone(cache.get("one"))
        self.assertIsNone(cache.get("three"))

    def test_cache_rejects_non_finite_ttl(self) -> None:
        cache: BoundedTTLCache[str, str] = BoundedTTLCache(1)
        for invalid_ttl in (float("nan"), float("inf"), True):
            with self.subTest(ttl=invalid_ttl), self.assertRaises(ValueError):
                cache.put("key", "value", invalid_ttl)


if __name__ == "__main__":
    unittest.main()
