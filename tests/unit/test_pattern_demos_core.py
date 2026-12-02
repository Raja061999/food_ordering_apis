"""Pattern demos 04-11, 14, 15 (core set): one test each, asserting the property the pattern exists for."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

DEMOS = Path(__file__).resolve().parents[2] / "examples" / "patterns"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, DEMOS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve string annotations through sys.modules
    spec.loader.exec_module(module)
    return module


def test_04_builder_refuses_an_incomplete_product() -> None:
    demo = _load("04_builder")
    # 29900 - 10 % (2990) = 26910; tax 5 % = 1345.5 -> 1346; total 28256
    assert demo.BillDirector().bill(29900, 1000, 500) == demo.Bill(29900, 2990, 1346, 28256)
    with pytest.raises(demo.IncompleteBillError, match="missing: discount, tax"):
        demo.BillBuilder().subtotal(100).build()


def test_05_adapter_translates_results_and_errors() -> None:
    demo = _load("05_adapter")
    sender = demo.AcmeAdapter(demo.AcmeSdk())
    assert sender.send("+919800000001", "hi") == "acme-0001"
    with pytest.raises(demo.SmsError, match="bad number"):  # the vendor's status code became the app's exception
        sender.send("98000", "hi")


def test_06_facade_compensates_a_failed_payment() -> None:
    demo = _load("06_facade")
    facade = demo.OrderFacade(demo.Inventory({"biryani": 5}))
    with pytest.raises(RuntimeError, match="declined"):
        facade.place_order("biryani", 5, 24_900)  # Rs 1245 > the decline limit
    assert facade.inventory.stock == {"biryani": 5} and facade.kitchen_tickets == []  # nothing half-done


def test_07_decorator_steps_stack_and_the_order_is_data() -> None:
    demo = _load("07_decorator")
    rows = demo.stack([demo.TenPercentOff, demo.PackagingFee, demo.FivePercentTax]).price(29900)
    # 29900 - 2990 = 26910 + 1000 = 27910; tax 5 % = 1395.5 -> 1396
    assert rows == [("items", 29900), ("discount", -2990), ("packaging", 1000), ("tax", 1396)]
    swapped = demo.stack([demo.PackagingFee, demo.TenPercentOff, demo.FivePercentTax]).price(29900)
    assert ("discount", -3090) in swapped  # the discount now also covers the fee: order matters, and lives in a list


def test_08_composite_rolls_up_through_any_depth() -> None:
    demo = _load("08_composite")
    inner = demo.Category("Biryani", [demo.Dish("Chicken", 29_900), demo.Dish("Veg", 19_900, available=False)])
    menu = demo.Category("Mains", [inner, demo.Category("Empty"), demo.Dish("Kebab", 24_900)])
    assert (menu.dish_count(), menu.min_price_paise()) == (3, 24_900)  # unavailable dish excluded from "from"


def test_09_proxy_caches_and_invalidates_by_version() -> None:
    demo = _load("09_proxy")
    db = demo.DbMenuRepository()
    repo = demo.CachedMenuRepository(db)
    assert repo.menu("koramangala") == repo.menu("koramangala") and db.queries == 1
    db.data["koramangala"].append("Haleem")
    assert "Haleem" not in repo.menu("koramangala")  # stale until invalidated: that is the trade-off
    repo.invalidate()
    assert "Haleem" in repo.menu("koramangala") and db.queries == 2


def test_10_iterator_hides_pages_and_stops_on_a_short_page() -> None:
    demo = _load("10_iterator")
    history = demo.OrderHistory(demo.fake_db(list(range(1, 8))), page_size=3)
    assert list(history) == [1, 2, 3, 4, 5, 6, 7] and history.pages_fetched == 3
    exact = demo.OrderHistory(demo.fake_db([1, 2, 3]), page_size=3)
    assert list(exact) == [1, 2, 3] and exact.pages_fetched == 2  # a full last page needs one more (empty) fetch


def test_11_observer_notifies_every_subscriber_without_coupling() -> None:
    demo = _load("11_observer")
    bus, seen = demo.EventBus(), []
    bus.subscribe(demo.MenuChanged, lambda e: seen.append(("cache", e.outlet)))
    bus.subscribe(demo.MenuChanged, lambda e: seen.append(("search", e.outlet)))
    assert bus.publish(demo.MenuChanged("hsr")) == 2
    assert seen == [("cache", "hsr"), ("search", "hsr")]


def test_14_state_rejects_illegal_transitions() -> None:
    demo = _load("14_state")
    order = demo.Order()
    assert order.state.customer_can_modify  # only PENDING may be modified
    order.state.move(order, "CONFIRMED")
    assert not order.state.customer_can_modify
    order.state.move(order, "DELIVERED")
    with pytest.raises(demo.InvalidTransitionError, match="DELIVERED -> CANCELLED"):
        order.state.move(order, "CANCELLED")  # terminal


def test_15_template_method_keeps_the_dedupe_step() -> None:
    demo = _load("15_template_method")
    consumer = demo.LoyaltyPoints()
    event = b'{"id": "e1", "amount_paise": "45000"}'
    assert [consumer.process(event), consumer.process(event)] == ["PROCESSED", "DUPLICATE"]
    assert consumer.points == 4  # handled once: the subclass never had to write the dedupe
