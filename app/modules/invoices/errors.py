"""
PURPOSE:    Invoice errors (7c-2), each mapped to one error code.
LAYER:      modules / invoices (domain)
DEPENDS ON: core.exceptions, static_data.error_codes
USED BY:    invoices (service, routers), outlets.service (series locked)
"""

from __future__ import annotations

from app.common.static_data.error_codes import ErrorCode
from app.core.exceptions import ConflictError, NotFoundError


class InvoiceNotIssuedError(NotFoundError):
    code = ErrorCode.INVOICE_NOT_ISSUED


class InvoiceSeriesLockedError(ConflictError):
    code = ErrorCode.INVOICE_SERIES_LOCKED
