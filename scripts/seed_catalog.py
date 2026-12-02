"""
PURPOSE:    Catalog volume for EXPLAIN evidence (Phase 3a): 20 ACTIVE outlets with delivery zones, a 3-level
            category tree, 5,000 products, 15,000 variants and ~15,000 per-outlet overrides. Deterministic (--seed).
LAYER:      scripts
DEPENDS ON: asyncpg (COPY), core.config, common.ids
USED BY:    `uv run python scripts/seed_bulk.py --preset catalog [--products 5000] [--outlets 20]`
            (seed_bulk delegates here), scripts/explain_catalog.py

RULE: refuses ENV=prod. Rows are tagged (outlet code `SEED-*`, slug/SKU prefix `seed-`/`SEED-`) and
      `--replace` deletes only tagged rows, so a dev database's hand-made data is never touched.
PERF: categories/products/variants/overrides go through COPY (binary); the 20 outlets and zones use INSERT
      (geography values need PostGIS functions). ANALYZE at the end so the planner sees the new volume.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import orjson

from app.common.ids import uuid7

CENTER = (12.9716, 77.5946)  # Bengaluru
ADJ = (
    "Classic",
    "Spicy",
    "Smoky",
    "Royal",
    "Home-style",
    "Tandoori",
    "Creamy",
    "Crispy",
    "Masala",
    "Chef's",
    "Hyderabadi",
    "Lucknowi",
    "Malabar",
    "Chettinad",
    "Punjabi",
    "Kolkata",
    "Ambur",
    "Dindigul",
    "Awadhi",
    "Goan",
)
BASE = (
    "Chicken",
    "Mutton",
    "Paneer",
    "Veg",
    "Egg",
    "Prawn",
    "Fish",
    "Mushroom",
    "Aloo",
    "Soya",
    "Keema",
    "Gobi",
    "Dal",
    "Chole",
    "Rajma",
)
DISH = (
    "Biryani",
    "Pulao",
    "Curry",
    "Tikka",
    "Kebab",
    "Korma",
    "Masala",
    "Roll",
    "Fried Rice",
    "Noodles",
    "Thali",
    "Kathi Roll",
    "Do Pyaza",
    "Handi",
    "Kadai",
    "65",
    "Lollipop",
    "Sizzler",
    "Wrap",
    "Bowl",
)
VEG_BASES = {"Paneer", "Veg", "Mushroom", "Aloo", "Soya", "Gobi", "Dal", "Chole", "Rajma"}
ROOTS = ("Biryani & Rice", "Curries", "Starters", "Breads", "Rolls & Wraps", "Chinese", "Desserts", "Beverages")
MID = ("Signature", "Regional", "Combos & Meals", "Light Bites")
LEAF = ("Bestsellers", "New")
SIZES = (("Half", 250), ("Regular", 400), ("Full", 700))
ALLERGENS = ("dairy", "gluten", "nuts", "egg", "soy", "shellfish", "mustard", "sesame")
TAGS = ("bestseller", "new", "chef-special", "kids", "jain", "high-protein", "low-oil", "party")


@dataclass(frozen=True, slots=True)
class CatalogSize:
    """How much to generate."""

    outlets: int = 20
    products: int = 5000
    variants_per_product: int = 3
    override_ratio: float = 0.05  # share of variants overridden per outlet


async def delete_seeded(conn: asyncpg.Connection) -> None:
    """Remove ONLY rows created by this script (tagged codes / slugs / SKUs)."""
    await conn.execute(
        "DELETE FROM outlet_variant_overrides o USING outlets t WHERE o.outlet_id = t.id AND t.code LIKE 'SEED-%'"
    )
    await conn.execute("DELETE FROM product_variants WHERE sku LIKE 'SEED-%'")
    await conn.execute("DELETE FROM products WHERE slug LIKE 'seed-%'")
    await conn.execute(
        "DELETE FROM categories WHERE slug LIKE 'seed-%' AND parent_id IS NOT NULL "
        "AND id NOT IN (SELECT DISTINCT parent_id FROM categories WHERE parent_id IS NOT NULL)"
    )
    for _ in range(3):  # leaves first, then their parents (RESTRICT FK)
        await conn.execute(
            "DELETE FROM categories c WHERE slug LIKE 'seed-%' AND NOT EXISTS "
            "(SELECT 1 FROM categories k WHERE k.parent_id = c.id)"
        )
    await conn.execute("DELETE FROM outlets WHERE code LIKE 'SEED-%'")


async def seed_catalog(conn: asyncpg.Connection, size: CatalogSize, seed: int) -> dict[str, int]:
    """Generate and load everything; returns row counts."""
    rng = random.Random(seed)  # noqa: S311 - deterministic test data, not security
    now = datetime.now(UTC)
    counts: dict[str, int] = {}
    started = time.perf_counter()

    # ---------------------------------------------------------------- outlets + zones (INSERT: geography)
    outlet_ids = []
    side = int(size.outlets**0.5) + 1
    for i in range(size.outlets):
        oid = uuid7()
        lat = CENTER[0] - 0.15 + 0.30 * (i // side) / max(side - 1, 1) + rng.uniform(-0.005, 0.005)
        lng = CENTER[1] - 0.15 + 0.30 * (i % side) / max(side - 1, 1) + rng.uniform(-0.005, 0.005)
        await conn.execute(
            "INSERT INTO outlets (id, code, name, address_line, city, state_code, pincode, location, timezone, "
            "fssai_number, gstin, is_open, status) VALUES ($1, $2, $3, $4, 'Bengaluru', '29', '560001', "
            "ST_SetSRID(ST_MakePoint($5, $6), 4326)::geography, 'Asia/Kolkata', '11223344556677', "
            "'29ABCDE1234F1Z5', true, 'ACTIVE')",
            oid,
            f"SEED-{i + 1:03d}",
            f"Seed Kitchen {i + 1}",
            f"{i + 1}, Seed Road",
            lng,
            lat,
        )
        d = 0.03  # ~3.3 km half-width square zone
        ring = [(lng - d, lat - d), (lng + d, lat - d), (lng + d, lat + d), (lng - d, lat + d), (lng - d, lat - d)]
        wkt = "POLYGON((" + ", ".join(f"{x} {y}" for x, y in ring) + "))"
        await conn.execute(
            "INSERT INTO delivery_zones (id, outlet_id, name, area, fee_paise, min_order_paise, eta_minutes) "
            "VALUES ($1, $2, 'Core', ST_GeogFromText($3), $4, 19900, $5)",
            uuid7(),
            oid,
            f"SRID=4326;{wkt}",
            rng.choice((0, 2000, 3000, 4000)),
            rng.randint(25, 45),
        )
        outlet_ids.append(oid)
    counts["outlets"] = counts["delivery_zones"] = len(outlet_ids)

    # ---------------------------------------------------------------- categories (3 levels)
    cat_rows: list[tuple[Any, ...]] = []
    leaves: list[Any] = []
    for r, root in enumerate(ROOTS):
        rid = uuid7()
        cat_rows.append((rid, None, root, f"seed-{r}", "", r, True))
        for m, mid in enumerate(MID):
            mid_id = uuid7()
            cat_rows.append((mid_id, rid, f"{mid} {root}", f"seed-{r}-{m}", "", m, True))
            for lf, leaf in enumerate(LEAF):
                leaf_id = uuid7()
                cat_rows.append((leaf_id, mid_id, f"{leaf} {mid}", f"seed-{r}-{m}-{lf}", "", lf, True))
                leaves.append(leaf_id)
    await conn.copy_records_to_table(
        "categories",
        records=cat_rows,
        columns=["id", "parent_id", "name", "slug", "description", "sort_order", "is_active"],
    )
    counts["categories"] = len(cat_rows)

    # ---------------------------------------------------------------- products + variants
    products: list[tuple[Any, ...]] = []
    variants: list[tuple[Any, ...]] = []
    for n in range(size.products):
        pid = uuid7()
        base = rng.choice(BASE)
        name = f"{rng.choice(ADJ)} {base} {rng.choice(DISH)}"
        published = rng.random() < 0.92
        products.append(
            (
                pid,
                rng.choice(leaves),
                "SIMPLE",
                name,
                f"seed-{n + 1}",
                f"{name}, cooked fresh.",
                base in VEG_BASES,
                rng.randint(0, 4),
                rng.sample(ALLERGENS, rng.randint(0, 2)),
                rng.sample(TAGS, rng.randint(0, 2)),
                orjson.dumps({"kcal": rng.randint(150, 900)}).decode(),
                "9963",
                "RESTAURANT_SERVICE",
                "PUBLISHED" if published else "DRAFT",
                now - timedelta(minutes=rng.randint(0, 525_600)) if published else None,
            )
        )
        base_price = rng.randrange(9900, 49900, 500)
        for s, (label, grams) in enumerate(SIZES[: size.variants_per_product]):
            price = int(base_price * (0.6, 1.0, 1.6)[s])
            variants.append(
                (
                    uuid7(),
                    pid,
                    f"SEED-{n + 1}-{s}",
                    label,
                    grams,
                    price,
                    price + rng.randint(0, 3) * 1000,
                    price // 2,
                    s,
                    True,
                )
            )
    await conn.copy_records_to_table(
        "products",
        records=products,
        columns=[
            "id",
            "category_id",
            "kind",
            "name",
            "slug",
            "description",
            "is_veg",
            "spice_level",
            "allergens",
            "tags",
            "nutrition",
            "hsn_code",
            "tax_class",
            "status",
            "published_at",
        ],
    )
    await conn.copy_records_to_table(
        "product_variants",
        records=variants,
        columns=[
            "id",
            "product_id",
            "sku",
            "label",
            "weight_grams",
            "price_paise",
            "mrp_paise",
            "cost_paise",
            "sort_order",
            "is_active",
        ],
    )
    counts["products"], counts["product_variants"] = len(products), len(variants)

    # ---------------------------------------------------------------- overrides
    overrides: list[tuple[Any, ...]] = []
    per_outlet = int(len(variants) * size.override_ratio)
    for oid in outlet_ids:
        for v in rng.sample(variants, per_outlet):
            unavailable = rng.random() < 0.3
            override_price: int | None = (
                None if unavailable else max(100, min(v[6], v[5] + rng.choice((-2000, -1000, 1000))))
            )
            overrides.append((uuid7(), oid, v[0], override_price, not unavailable, 1))
    await conn.copy_records_to_table(
        "outlet_variant_overrides",
        records=overrides,
        columns=["id", "outlet_id", "variant_id", "price_paise", "is_available", "version"],
    )
    counts["outlet_variant_overrides"] = len(overrides)

    for table in (
        "outlets",
        "delivery_zones",
        "categories",
        "products",
        "product_variants",
        "outlet_variant_overrides",
    ):
        await conn.execute(f"ANALYZE {table}")
    counts["seconds"] = round(time.perf_counter() - started, 1)  # type: ignore[assignment]
    return counts
