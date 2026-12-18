from __future__ import annotations

import json
from pathlib import Path

from .model import InventoryError, Item


class Store:
    """Items by SKU, saved to a JSON file on every change."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._items: dict[str, Item] = {}
        if self.path.exists():
            for raw in json.loads(self.path.read_text(encoding="utf-8")):
                item = Item.from_dict(raw)
                self._items[item.sku] = item

    def _save(self) -> None:
        data = [i.to_dict() for i in sorted(self._items.values(), key=lambda i: i.sku)]
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")

    def add(self, item: Item) -> None:
        if item.sku in self._items:
            raise InventoryError(f"{item.sku} already exists")
        self._items[item.sku] = item
        self._save()

    def get(self, sku: str) -> Item:
        try:
            return self._items[sku]
        except KeyError:
            raise InventoryError(f"no item {sku}") from None

    def all(self) -> list[Item]:
        return sorted(self._items.values(), key=lambda i: i.sku)

    def adjust(self, sku: str, delta: int) -> Item:
        item = self.get(sku)
        updated = Item(item.sku, item.name, item.quantity + delta)
        self._items[sku] = updated
        self._save()
        return updated
