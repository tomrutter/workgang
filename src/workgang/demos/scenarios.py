"""The scenarios. T83 adds ``smoke``, which proves the harness; T84–T89 add the six demonstrations."""
from __future__ import annotations

from ..engine import Engine
from . import scenario, tests_check

LOW_STOCK = ("def low_stock(store, below=5): return [i for i in store.all() if i.quantity < below]")
LOW_STOCK_TEST = ('def test_low_stock(tmp_path): from inventory import Item, Store; '
                  'from inventory.report import low_stock; s = Store(tmp_path / "i.json"); '
                  's.add(Item("A1", "Widget", 1)); s.add(Item("B2", "Gadget", 9)); '
                  'assert [i.sku for i in low_stock(s)] == ["A1"]')


@scenario("smoke", "One task, start to finish",
          "A single build task adds a low-stock report with a test; the gate runs the project's tests and it lands.",
          max_tasks=2)
def smoke(e: Engine) -> None:
    g = e.create_goal("Report low stock", "Let the inventory list items that are running low.", auto_plan=False)
    p = e.create_plan(g.id, "Low-stock report", "One small feature.", with_planner=False,
                      scope=["inventory/**", "tests/**"])
    e.create_task(p.id, "Add a low-stock report", "build",
                  "Add `inventory/report.py` with `low_stock(store, below=5)` returning the items whose quantity is "
                  "below the threshold, sorted by SKU, and a test for it.\n\n"
                  f"fake: write inventory/report.py {LOW_STOCK}\n"
                  f"fake: write tests/test_report.py {LOW_STOCK_TEST}\n"
                  "fake: commit Add a low-stock report",
                  scope=["inventory/**", "tests/**"], acceptance=tests_check())
