"""Pattern demos 02 (Factory Method), 03 (Abstract Factory) and 12 (Strategy)."""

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


def test_factory_method_each_creator_builds_its_sender() -> None:
    demo = _load("02_factory_method")
    expected = {
        "sms": demo.SmsSender,
        "email": demo.EmailSender,
        "push": demo.PushSender,
        "whatsapp": demo.WhatsAppSender,
    }
    for channel, creator in demo.CREATORS.items():
        assert isinstance(creator.create_sender(), expected[channel])
        # Shared creator logic runs unchanged for every channel.
        assert creator.notify("u1", "  hi  ").startswith(f"{channel}:u1")


def test_factory_method_new_channel_needs_no_pipeline_change() -> None:
    demo = _load("02_factory_method")

    class SlackSender(demo.NotificationSender):  # type: ignore[name-defined, misc]
        def send(self, message: object) -> str:
            return "slack:ok"

    class SlackCreator(demo.NotificationSenderCreator):  # type: ignore[name-defined, misc]
        def create_sender(self) -> object:
            return SlackSender()

    assert SlackCreator().notify("u", "x") == "slack:ok"


@pytest.mark.parametrize(
    ("env", "families"),
    [
        ("local", ("MockGateway", "ConsoleSms", "ConsoleEmail", "LocalS3Storage")),
        ("aws", ("RazorpayGateway", "SnsSms", "SesEmail", "S3Storage")),
    ],
)
def test_abstract_factory_builds_a_consistent_family(env: str, families: tuple[str, ...]) -> None:
    demo = _load("03_abstract_factory")
    factory = demo.FACTORIES[env]()
    products = (factory.payment_gateway(), factory.sms(), factory.email(), factory.storage())
    assert tuple(type(p).__name__ for p in products) == families
    assert len(demo.checkout(factory, 100)) == 4


# ---------------------------------------------------------------- 12 Strategy
def test_strategy_each_coupon_type_is_selected_from_data() -> None:
    demo = _load("12_strategy")
    cart = demo.Cart(unit_prices_paise=(34900, 19900, 19900), delivery_fee_paise=4000)  # items 74700
    cases = [
        ({"type": "PERCENT", "percent_bps": 2000, "max_discount_paise": 10000}, demo.Percent, 10000),  # 14940 capped
        ({"type": "PERCENT", "percent_bps": 1250, "max_discount_paise": None}, demo.Percent, 9338),  # 9337.5 half-up
        ({"type": "FLAT", "flat_paise": 15000}, demo.Flat, 15000),
        ({"type": "FREE_DELIVERY"}, demo.FreeDelivery, 4000),
        ({"type": "BOGO"}, demo.Bogo, 19900),  # pairs (34900, 19900) -> 19900 free; last 19900 pays
    ]
    for row, cls, off in cases:
        strategy = demo.strategy_for(row)
        assert isinstance(strategy, cls)
        assert demo.Checkout(strategy).payable_paise(cart) == 74700 + 4000 - off


def test_strategy_extension_needs_no_change_to_the_context() -> None:
    demo = _load("12_strategy")

    class TenOff(demo.DiscountStrategy):  # type: ignore[name-defined, misc]
        def discount(self, cart: object) -> object:
            return demo.Discount(items_paise=10)

    assert demo.Checkout(TenOff()).payable_paise(demo.Cart((100,), 0)) == 90
    assert demo.Flat(500).discount(demo.Cart((100,), 0)).items_paise == 100  # never more than the items


def test_strategy_tax_split_sums_exactly() -> None:
    demo = _load("12_strategy")
    for tax in (0, 1, 1001, 99999):
        intra = demo.tax_strategy("29", "29").split(tax)
        assert set(intra) == {"CGST", "SGST"} and sum(intra.values()) == tax
        assert demo.tax_strategy("29", "33").split(tax) == {"IGST": tax}
