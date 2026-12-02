"""
PURPOSE:    Model registry: imports every module's ORM models so `Base.metadata` is complete for Alembic
            autogenerate and for tests that create schemas.
LAYER:      persistence
DEPENDS ON: common.base.models, modules/*/models.py (added per phase)
USED BY:    alembic/env.py

HOW TO EXTEND: when a module gains models, add `import app.modules.<module>.models  # noqa: F401` below.
"""

from __future__ import annotations

import app.core.migration_undo
import app.messaging.bookkeeping
import app.messaging.outbox
import app.modules.admin_users.models
import app.modules.audit.models
import app.modules.auth.models
import app.modules.cart.models
import app.modules.catalog.models
import app.modules.checkout.models
import app.modules.coupons.models
import app.modules.customers.models
import app.modules.delivery.models
import app.modules.flags.models
import app.modules.inventory.models
import app.modules.invoices.models
import app.modules.kitchen.models
import app.modules.media.models
import app.modules.notifications.models
import app.modules.orders.models
import app.modules.outlets.models
import app.modules.payments.models
import app.modules.pos.models
import app.modules.purchasing.models
import app.modules.rbac.models
import app.modules.wallet.models
import app.scheduler.models  # noqa: F401
from app.common.base.models import Base

metadata = Base.metadata
