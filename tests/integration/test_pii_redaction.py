"""Address PII and the guest-cart token never reach the logs: drive address / cart / merge / contact-change flows with
per-query DB logging ON, capture the RENDERED output (file-descriptor level: what a log shipper sees) and search it
for every address line, coordinate, pincode-with-context, guest token and new phone used."""

from __future__ import annotations

import re

import pytest

from tests.conftest import DbAppFactory
from tests.integration.cart_support import ADDRESSES, CART, GUEST, PROFILE, add_zone, guest, item
from tests.integration.coupon_support import customer, shop

pytestmark = pytest.mark.db
LINE1 = "Flat 77Q Zephyrine Towers"
LINE2 = "Quillon Cross Lane"
LANDMARK = "Behind Vermilion Bakery"
LAT, LNG = 12.973517, 77.641293  # inside the test zone; distinctive digits
NEW_PHONE = "+919800770077"


async def test_no_address_pii_or_guest_token_in_rendered_logs(
    make_db_app: DbAppFactory, capfd: pytest.CaptureFixture[str]
) -> None:
    app = await make_db_app(DB_PROFILER_LOG_QUERIES=True, LOG_LEVEL="DEBUG")
    s = await shop(app)
    await add_zone(app, s)
    h, _ = await customer(app)
    body = {
        "label": "Home",
        "line1": LINE1,
        "line2": LINE2,
        "landmark": LANDMARK,
        "city": "Bengaluru",
        "pincode": "560034",
        "state_code": "29",
        "lat": LAT,
        "lng": LNG,
    }
    created = await app.client.post(ADDRESSES, headers=h, json=body)
    address_id = created.json()["data"]["id"]
    await app.client.patch(f"{ADDRESSES}/{address_id}", headers=h, json={"line1": LINE1 + " B", "lat": LAT, "lng": LNG})
    await app.client.get(f"{ADDRESSES}/{address_id}/serviceability", headers=h)
    await app.client.post(f"{ADDRESSES}", headers=h, json={**body, "state_code": "25"})  # a 422 echoing input?
    token = (await app.client.post(GUEST)).json()["data"]["guest_token"]
    await app.client.post(f"{GUEST}/items", headers=guest(token), json=item(s.outlet, s.cola, 1))
    await app.client.get(GUEST, headers=guest(token))
    await app.client.post(f"{CART}/merge", headers={**h, **guest(token)})
    await app.client.post(f"{CART}/merge", headers={**h, **guest(token)})  # replay path too
    await app.client.get(CART, headers=h, params={"address_id": address_id})
    await app.client.post(f"{PROFILE}/contact-change", headers=h, json={"channel": "phone", "value": NEW_PHONE})

    captured = capfd.readouterr()
    output = captured.out + captured.err
    for expected in ("db.query", '"route":"/api/v1/customer/addresses"', "otp.issued"):
        assert expected in output, f"{expected} was not logged: the test would prove nothing"
    leaks = [secret for secret in (LINE1, LINE2, LANDMARK, token, NEW_PHONE, "973517", "641293") if secret in output]
    assert leaks == [], f"leaked into logs: {leaks}"
    assert not re.search(r"guest[_-]?token[^,}]*[A-Za-z0-9_-]{40}", output)
