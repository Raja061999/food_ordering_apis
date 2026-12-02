# 0019. GST: integer per-line tax, split by amount, place of supply as a setting

* Status: Accepted · Date: 2026-10-20 · Phase 5a-2
* Code: `app/pricing/tax.py`, `app/pricing/calculators.py` (`TaxStep`), `app/core/config.py` (pricing block),
  `app/common/static_data/tax_slabs.py`, `app/common/static_data/pricing.py`
* Tests: `tests/unit/test_pricing_golden.py`, `tests/unit/test_pricing_rules.py`, `tests/unit/test_pricing_properties.py`,
  `tests/integration/test_cart_pricing.py::test_same_cart_intra_and_inter_state`

> **Note: confirm with a CA.** The tax rules below are engineering defaults chosen to be configurable. Which slab
> applies to fees charged with restaurant service, and which place-of-supply rule applies, are questions for a
> chartered accountant. They do not block the code: both are settings, included in `pricing_hash`, and golden-tested
> in both modes.

## Context
Every rupee on an invoice must add up exactly:
* line taxes to tax totals;
* CGST + SGST to the line's tax;
* taxable value + tax to the price in inclusive mode.

Floats cannot guarantee that. Neither can splitting a rate and rounding each half: 2.5 % + 2.5 % rounded separately
can lose a paisa.

## Decision

### 1. Integer arithmetic only
* Money is integer paise. Rates are basis points (5 % = 500).
* Rounding is half-up: `half_up(n, d) = (2n + d) // (2d)`.
* A test fails on any float literal, `float()` or `/` in `app/pricing`.

### 2. Inclusive and exclusive (`TAX_MODE`, default INCLUSIVE)
* **Inclusive** (menu prices contain GST): `tax = amount x rate / (10000 + rate)`, `taxable = amount - tax`,
  line total = amount.
* **Exclusive:** `tax = amount x rate / 10000`, `taxable = amount`, line total = amount + tax.
* Tax is rounded ONCE per line, on the amount after the coupon discount. GST is on the transaction value after
  discount.
* **There is no grand-total round-off.** The grand total is the exact sum of line totals and fee totals.

### 3. Split the AMOUNT, not the rate
* **Intra-state:** CGST = tax // 2, SGST = tax - CGST. The odd paisa goes to SGST, so CGST + SGST is always exactly the
  line's tax.
* **Inter-state:** IGST = tax.
* `tax_slabs.tax_heads` (the rate split) stays for display only.

### 4. Place of supply (`PLACE_OF_SUPPLY_RULE`)
* **DESTINATION (default):** the delivery address's state. The same state as the outlet means intra-state; another
  state means inter-state.
  * Without an address, the outlet's state is ASSUMED: `place_of_supply_assumed: true` and `totals_complete: false`,
    so the UI can say the tax may change.
* **OUTLET:** always the outlet's state, so always intra-state.
* The outlet's state is its GSTIN state. CHECK `gstin_matches_state` (migration 0017) keeps `state_code` and the GSTIN
  prefix consistent.

### 5. Fees are their own lines (decision 1)
* Packaging (`PACKAGING_FEE_PAISE`, default 1000) and delivery (the zone's fee) are separate breakdown lines. Each
  has its own slab (`*_FEE_RATE_BPS`, default 500) and SAC (`*_FEE_SAC`, default 996331), and is rounded on its own.
* Fees follow the same inclusive / exclusive mode as items.
* `TAX_RULES`' 18 % PACKAGING / DELIVERY rows describe goods and stand-alone delivery services. They are NOT used for
  a restaurant order's fees (marked in `tax_slabs.py`).
* **Known simplification:** a cart mixing slabs (5 % food + 18 % aerated drinks) still taxes its fees at the one
  configured fee slab. Confirm with the CA whether a mixed supply needs the "principal supply" slab.

### 6. Missing configuration blocks; it is never 0 % (decision 4)
* A line without a slab, a charged fee without a slab, or an outlet without a state or GSTIN gives
  `TAX_CONFIG_MISSING`. The detail lists what is missing (`LINE:2`, `FEE:PACKAGING`, `OUTLET_GSTIN`), the tax is
  `null` (not a 0 % line), and `totals_complete` is false.
* **Unreachable from today's schema:** `products.tax_class` is NOT NULL with a CHECK against `ItemTaxClass`, and
  outlets require state and GSTIN.
  * So it is tested at the engine level, plus a guard test that every `ItemTaxClass` has a `TAX_RULES` entry.
  * A new class without a rule fails CI, not a customer's cart.

### 7. Combos (decision 6)
A combo is one line with its own variant, price, HSN and slab; its components are not split for tax. It is
unavailable when any component is not orderable at the outlet (the catalog's rule).

## Alternatives
* **Decimal:** exact, but slower, easy to mix with floats by accident, and still needs an explicit rounding rule.
  Integer paise with one rounding function is simpler and is what payment gateways use.
* **Round the grand total to the rupee:** rejected. It creates a round-off line that must be reported separately,
  and the per-line sums no longer match the total.
* **Tax the pre-discount amount:** rejected. GST is on the value actually charged.

## Consequences
* 5b invoices print exactly the breakdown's lines: per-line HSN/SAC, taxable value, CGST / SGST / IGST.
* Changing a slab, a SAC, the mode or the rule changes `pricing_hash`, so a cart priced before the change is
  detected as stale at checkout.
