"""Exact candidate lookup for the existing 64-bit Hamming-distance screen."""
from collections import defaultdict

class NearHashIndex:
    """Exact Hamming <=2 lookup, using three disjoint 64-bit hash segments.

    With at most two differing bits, at least one segment is identical. This
    avoids an all-pairs scan while retaining every candidate the v3 check finds.
    Hash matches are review candidates, not proof of common recording sessions.
    """
    def __init__(self):
        self.buckets = defaultdict(set)
        self.values = {}

    @staticmethod
    def keys(value):
        if not isinstance(value, int) or not 0 <= value < 2**64:
            raise ValueError("Require a 64-bit perceptual hash")
        return [(0, value & ((1 << 22)-1)),
                (1, (value >> 22) & ((1 << 21)-1)), (2, value >> 43)]

    def nearby(self, value):
        candidates = set().union(*(self.buckets[k] for k in self.keys(value)))
        return {k for k in candidates if (self.values[k] ^ value).bit_count() <= 2}

    def add(self, identity, value):
        if identity in self.values:
            raise ValueError("Duplicate hash-index identity")
        self.values[identity] = value
        for key in self.keys(value):
            self.buckets[key].add(identity)

