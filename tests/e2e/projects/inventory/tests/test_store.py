import pytest

from inventory import InventoryError, Item, Store


def test_add_get_and_persist(tmp_path):
    path = tmp_path / "items.json"
    s = Store(path)
    s.add(Item("A1", "Widget", 3))
    assert Store(path).get("A1") == Item("A1", "Widget", 3)


def test_adjust_and_no_negative(tmp_path):
    s = Store(tmp_path / "items.json")
    s.add(Item("A1", "Widget", 3))
    assert s.adjust("A1", -2).quantity == 1
    with pytest.raises(InventoryError):
        s.adjust("A1", -5)


def test_duplicate_and_missing(tmp_path):
    s = Store(tmp_path / "items.json")
    s.add(Item("A1", "Widget"))
    with pytest.raises(InventoryError):
        s.add(Item("A1", "Other"))
    with pytest.raises(InventoryError):
        s.get("B2")
