from __future__ import annotations

from dataclasses import asdict, dataclass


class InventoryError(ValueError):
    pass


@dataclass(frozen=True)
class Item:
    sku: str
    name: str
    quantity: int = 0

    def __post_init__(self) -> None:
        if not self.sku or not self.sku.strip():
            raise InventoryError("an item needs a SKU")
        if self.quantity < 0:
            raise InventoryError(f"quantity of {self.sku} cannot be negative")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Item":
        return cls(sku=str(data["sku"]), name=str(data.get("name", "")), quantity=int(data.get("quantity", 0)))
