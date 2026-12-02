"""
PURPOSE:    The cart (Phase 5a): one ACTIVE cart per customer or per guest token, bound to one outlet; lines are
            (variant, qty) only. Postgres is the source of truth: carts and prices are never cached.
LAYER:      modules / cart
DEPENDS ON: catalog, outlets, coupons (validate pipeline), customers
USED BY:    app.api.customer_app; 5a-2 pricing; 5b checkout
"""
