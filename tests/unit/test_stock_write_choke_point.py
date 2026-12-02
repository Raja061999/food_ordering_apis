"""
Architecture test (Phase 8c-3b Part 0b, ADR 0039): every write that can change FREE stock or what a dish NEEDS goes
through ONE choke point, so the menu overlay's bumps cannot be bypassed:
  - stock quantities (inventory_stock on_hand / reserved, inventory_batches qty_remaining / expires_on, hold rows) are
    written only inside inventory.stock (Movements + the StockPort), whose movers end in `watch_levels` (crossings) or
    `hold_check` (the hold's crossings);
  - recipes and combo components are written only by the functions that call `lock_menu_inputs` first.
Fails on: an attribute assignment to those columns, an ORM insert/update/delete of those models, or raw SQL that
writes those tables, anywhere else in app/.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "app"
STOCK_COLUMNS = {"on_hand", "reserved", "qty_remaining", "expires_on"}
MODELS = {"InventoryStock", "InventoryBatch", "StockHold", "StockHoldLine", "RecipeLine", "ComboItem"}
TABLES = r"(inventory_stock|inventory_batches|stock_holds|stock_hold_lines|recipe_lines|combo_items)"
RAW_WRITE = re.compile(rf"\b(UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+{TABLES}\b", re.IGNORECASE)

# (file, function): the ONLY places allowed to write, and why
ALLOWED = {
    ("modules/inventory/stock.py", "*"): "the choke point: Movements + InventoryStockPort",
    ("modules/inventory/service.py", "set_recipe"): "calls lock_menu_inputs(bump='recipe') first",
    ("modules/catalog/repository.py", "replace_combo_items"): "only via CatalogService.set_combo_items (locks first)",
    ("modules/inventory/expiry_watch.py", "*"): "UPDATE ... SET expiry_alert_stage only (no quantity; bumps EXPIRED)",
}
# writers outside stock.py must take the menu-input lock before writing
MUST_LOCK = {("modules/inventory/service.py", "set_recipe"), ("modules/catalog/service.py", "set_combo_items")}


def _functions(tree: ast.AST) -> list[tuple[str, ast.AST]]:
    return [(n.name, n) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _allowed(rel: str, fn: str) -> bool:
    return (rel, "*") in ALLOWED or (rel, fn) in ALLOWED


def _violations(root: Path = ROOT) -> list[str]:  # noqa: PLR0912 - one branch per kind of write
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = str(path.relative_to(root))
        tree = ast.parse(path.read_text())
        owner: dict[int, str] = {}
        for name, func in _functions(tree):
            for node in ast.walk(func):
                owner.setdefault(id(node), name)
        for node in ast.walk(tree):
            fn = owner.get(id(node), "<module>")
            bad = None
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Attribute) and t.attr in STOCK_COLUMNS and not _model_field_default(path):
                        bad = f"assigns .{t.attr}"
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id
                in (
                    "insert",
                    "update",
                    "delete",
                )
            ):
                if node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in MODELS:
                    bad = f"{node.func.id}({node.args[0].id})"
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in MODELS:
                if node.func.id in {"InventoryBatch", "StockHold", "StockHoldLine", "RecipeLine", "ComboItem"}:
                    bad = f"new {node.func.id}(...)"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and RAW_WRITE.search(node.value):
                bad = f"raw SQL {RAW_WRITE.search(node.value).group(0)!r}"  # type: ignore[union-attr]
            if bad and not _allowed(rel, fn) and not rel.startswith("modules/inventory/models.py"):
                found.append(f"{rel}::{fn}: {bad}")
    return found


def _model_field_default(path: Path) -> bool:
    return path.name in {"models.py", "schemas.py"}  # column definitions / response mapping, not writes


def test_no_stock_or_recipe_write_bypasses_the_choke_point() -> None:
    assert _violations() == []


def test_recipe_and_combo_writers_take_the_menu_input_lock() -> None:
    for rel, name in MUST_LOCK:
        tree = ast.parse((ROOT / rel).read_text())
        fn = dict(_functions(tree))[name]
        calls = {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        assert "lock_menu_inputs" in calls, f"{rel}::{name} must call lock_menu_inputs before writing"


def test_the_checker_catches_a_direct_write(tmp_path: Path) -> None:
    """The scan itself works: a planted write outside the choke point is reported."""
    bad = tmp_path / "modules" / "rogue.py"
    bad.parent.mkdir(parents=True)
    bad.write_text(
        "async def sneak(stock, session):\n"
        "    stock.on_hand -= 5\n"
        "    await session.execute('UPDATE inventory_stock SET reserved = 0')\n"
    )
    assert _violations(tmp_path) == [
        "modules/rogue.py::sneak: assigns .on_hand",
        "modules/rogue.py::sneak: raw SQL 'UPDATE inventory_stock'",
    ]
