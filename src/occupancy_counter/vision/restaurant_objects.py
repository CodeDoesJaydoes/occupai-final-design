"""Semantic detection classes: furniture is never included in the people count."""
from collections import Counter


def restaurant_classes(names: dict[int, str]) -> dict[str, int]:
    aliases = {'person': 'person', 'dining table': 'table', 'table': 'table', 'chair': 'chair'}
    categories = {}
    for class_id, label in names.items():
        kind = aliases.get(label.strip().lower())
        if kind:
            if kind in categories:
                raise ValueError(f'Ambiguous model class for {kind}')
            categories[kind] = int(class_id)
    if 'person' not in categories:
        raise ValueError('Select a detector with a named person class')
    return categories


def object_counts(class_ids: list[int], categories: dict[str, int]) -> dict[str, int | None]:
    counts = Counter(map(int, class_ids))
    return {kind: counts[categories[kind]] if kind in categories else None
            for kind in ('person', 'table', 'chair')}
