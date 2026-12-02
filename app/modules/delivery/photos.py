"""
PURPOSE:    Photo proof of delivery (9c-3, ADR 0047): a rider's optional handover / doorstep photo on their delivery
            (start the upload, complete it), who may see it (the rider, the outlet's staff with delivery:photo_read,
            the order's customer) and its retention (the delivery.photos_purge job).
LAYER:      modules / delivery (application)
DEPENDS ON: media (FileUploadFacade, served_object, audit_sensitive_read, the upload states), delivery (models,
            errors), core.storage
USED BY:    delivery.router_rider (start / complete / mine), delivery.router_admin (staff view), orders.router (the
            customer's view), scheduler.registry (delivery.photos_purge)

RULES:
  - Optional everywhere: no handover waits for a photo, and pay never reads it (attempt proof stays 9c-2a's).
  - When: from PICKED_UP until DELIVERY_PHOTO_WINDOW_MINUTES after DELIVERED / FAILED, by the delivery's rider.
  - ONE photo per delivery. Claimed by ONE conditional UPDATE (owner + window + no live photo), after the upload row
    exists and with no S3 call under the delivery's row lock (the 9c-2b-2 rule: never hold a lock across an external
    call). The loser of two concurrent starts has its upload aborted (compensation). A photo that ended REJECTED /
    ABORTED / EXPIRED / FAILED may be replaced (the old one, if it has objects, is purged as an orphan).
  - Only the re-encoded `main` derivative is ever served (media.proxy.served_object: EXIF / GPS dropped), through a
    short-lived presigned GET. Staff views are audited (`upload.download`); the photo is never in an event, a live
    frame or a log (logs carry ids only).
  - Retention: purged (original + derivatives deleted, the upload PURGED) DELIVERY_PHOTO_RETENTION_DAYS after the
    delivery finished; an upload never linked to a delivery after DELIVERY_PHOTO_ORPHAN_HOURS.
LOCKS: start = the one delivery row (the claim UPDATE, no S3 call under it), committed; complete = the upload row
(media's own rule); purge = the due upload rows (FOR UPDATE SKIP LOCKED: two runs never take the same rows). The
purge deletes the objects FIRST and marks the rows PURGED in the same transaction: a crash in between leaves READY
rows whose objects are already gone, which the next run deletes again (a no-op) and marks. Those locks are held
across the S3 deletes on purpose: they are rows nothing else writes any more (a photo past retention).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ARRAY, Uuid, bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.static_data.delivery import DeliveryStatus
from app.common.static_data.upload_rules import UploadCategory
from app.common.static_data.upload_states import USABLE_STATES, FileUploadState
from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.core.storage import StorageProvider
from app.core.uow import UnitOfWork
from app.modules.auth.principal import Principal
from app.modules.delivery.errors import DeliveryPhotoExistsError, DeliveryPhotoWindowClosedError
from app.modules.delivery.models import Delivery, Rider
from app.modules.media.access import audit_sensitive_read
from app.modules.media.facade import FileUploadFacade, InitResult
from app.modules.media.models import FileUpload
from app.modules.media.pipeline import derivatives_prefix
from app.modules.media.proxy import served_object
from app.modules.orders.models import Order

log = get_logger()
S = FileUploadState
PHOTO = UploadCategory.DELIVERY_PHOTO
PHOTO_CATEGORIES = frozenset({PHOTO})
# A delivery's photo may be REPLACED when the old one never became usable (or failed processing).
REPLACEABLE = (S.REJECTED.value, S.ABORTED.value, S.EXPIRED.value, S.FAILED.value)
FINISHED = (DeliveryStatus.DELIVERED.value, DeliveryStatus.FAILED.value)
PURGE_BATCH = 200

# THE claim: one statement decides "may this rider attach this upload to this delivery now". Two concurrent starts
# both pass the friendly pre-check; the row lock this UPDATE takes makes the second re-evaluate the WHERE against the
# first's committed photo_upload_id, so exactly one wins.
CLAIM = text(f"""
UPDATE deliveries d SET photo_upload_id = :u, version = d.version + 1, updated_at = now()
WHERE d.id = :d AND d.rider_id = :r
  AND (d.status = 'PICKED_UP'
       OR (d.status IN {FINISHED!r} AND d.finished_at >= now() - make_interval(mins => :w)))
  AND (d.photo_upload_id IS NULL
       OR EXISTS (SELECT 1 FROM file_uploads f WHERE f.id = d.photo_upload_id AND f.state IN {REPLACEABLE!r}))
RETURNING d.id
""").bindparams(bindparam("u", type_=Uuid()), bindparam("d", type_=Uuid()), bindparam("r", type_=Uuid()))  # noqa: S608

# The purge queue: live delivery photos (objects on storage) past retention, or never linked past the orphan age.
# PERF: ix_file_uploads_delivery_photo_live (live photos only), uq_deliveries_photo_upload (the join).
DUE = text(f"""
SELECT f.id, f.bucket, f.object_key FROM file_uploads f
LEFT JOIN deliveries d ON d.photo_upload_id = f.id
WHERE f.category = '{PHOTO.value}' AND f.state IN ('READY', 'FAILED')
  AND ((d.id IS NULL AND f.created_at < now() - make_interval(hours => :orphan_h))
       OR d.finished_at < now() - make_interval(days => :days))
ORDER BY f.created_at
LIMIT :n
FOR UPDATE OF f SKIP LOCKED
""")  # noqa: S608 - constants
MARK_PURGED = text(
    "UPDATE file_uploads SET state = 'PURGED', derivatives = '{}'::jsonb, event_version = event_version + 1,"
    " updated_at = now() WHERE id = ANY(:ids) AND state IN ('READY', 'FAILED')"
).bindparams(bindparam("ids", type_=ARRAY(Uuid())))


@dataclass(frozen=True, slots=True)
class PhotoView:
    """What a viewer gets: the upload's state and, once READY, a short-lived link to the clean copy."""

    delivery_id: uuid.UUID
    attempt: int
    state: str
    url: str | None
    expires_at: datetime | None


def in_window(d: Delivery, now: datetime, settings: Settings) -> bool:
    """The friendly pre-check (the CLAIM re-checks it on the DB clock)."""
    if d.status == DeliveryStatus.PICKED_UP:
        return True
    if d.status in FINISHED and d.finished_at is not None:
        return d.finished_at >= now - timedelta(minutes=settings.DELIVERY_PHOTO_WINDOW_MINUTES)
    return False


class DeliveryPhotos:
    """
    PATTERN:      Facade (over media's FileUploadFacade + the delivery row) with a compensating step.
    WHY:          A photo touches S3, the upload's state machine and the delivery row, and "one per delivery" has to
                  hold under concurrent taps without an S3 call under the delivery's lock. Keeping that in one class
                  means the rider, staff and customer routes cannot each get the order of steps (or the
                  derivative-only rule) slightly different.
    HOW TO EXTEND: another proof artefact (a signature image) = another FEATURE_ONLY category + the same claim on its
                  own column; a new viewer = a method that resolves the delivery, then `_view`.
    USED BY:      delivery.router_rider, delivery.router_admin, orders.router (customer), the purge job (purge_due).
    """

    def __init__(self, uow: UnitOfWork, storage: StorageProvider, settings: Settings, actor: Principal) -> None:
        self.uow = uow
        self.storage = storage
        self.settings = settings
        self.actor = actor

    # ------------------------------------------------------------ the rider
    async def _my_delivery(self, delivery_id: uuid.UUID) -> Delivery:
        found = (
            await self.uow.session.execute(
                select(Delivery)
                .join(Rider, Rider.id == Delivery.rider_id)
                .where(Delivery.id == delivery_id, Rider.admin_user_id == self.actor.subject_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if found is None:  # RULE: another rider's delivery is "not found" (no id probing)
            raise NotFoundError("Delivery not found")
        return found

    async def start(
        self, delivery_id: uuid.UUID, *, filename: str, content_type: str, size: int, sha256: str | None
    ) -> InitResult:
        """Start the photo's upload: pre-check, create the upload (media), claim the delivery, or compensate."""
        d = await self._my_delivery(delivery_id)
        if not in_window(d, datetime.now(UTC), self.settings):
            raise DeliveryPhotoWindowClosedError()
        if d.photo_upload_id is not None:
            current = await self.uow.session.get(FileUpload, d.photo_upload_id)
            if current is not None and current.state not in REPLACEABLE:
                raise DeliveryPhotoExistsError()
        rider_id = d.rider_id
        await self.uow.commit()  # nothing held while S3 is called
        media = FileUploadFacade(self.uow, self.storage, self.settings)
        result = await media.init(
            self.actor,
            category=PHOTO,
            filename=filename,
            content_type=content_type,
            size=size,
            sha256=sha256,
            allowed=PHOTO_CATEGORIES,
        )
        upload_id = result.upload.id  # captured: a rollback below expires the ORM row (no lazy load after it)
        won = (
            await self.uow.session.execute(
                CLAIM,
                {
                    "u": upload_id,
                    "d": delivery_id,
                    "r": rider_id,
                    "w": self.settings.DELIVERY_PHOTO_WINDOW_MINUTES,
                },
            )
        ).scalar_one_or_none()
        if won is None:
            await self.uow.rollback()
            await media.abort(self.actor, upload_id)  # compensation: the S3 parts freed, the row ABORTED
            fresh = await self._my_delivery(delivery_id)
            if not in_window(fresh, datetime.now(UTC), self.settings):
                raise DeliveryPhotoWindowClosedError()
            raise DeliveryPhotoExistsError()
        await self.uow.commit()
        log.info("delivery.photo_started", delivery_id=str(delivery_id), upload_id=str(upload_id))
        return result

    async def complete(self, delivery_id: uuid.UUID, parts: list[tuple[int, str]]) -> FileUpload:
        """Assemble + verify (media; idempotent). Allowed after the window if the upload was started inside it."""
        d = await self._my_delivery(delivery_id)
        if d.photo_upload_id is None:
            raise NotFoundError("This delivery has no photo upload; start one first")
        upload_id = d.photo_upload_id
        await self.uow.commit()
        upload = await FileUploadFacade(self.uow, self.storage, self.settings).complete(self.actor, upload_id, parts)
        log.info("delivery.photo_uploaded", delivery_id=str(delivery_id), upload_id=str(upload.id), state=upload.state)
        return upload

    async def mine(self, delivery_id: uuid.UUID) -> PhotoView:
        d = await self._my_delivery(delivery_id)
        return await self._view(d, audit=False)

    # ------------------------------------------------------------ staff (delivery:photo_read, outlet-scoped route)
    async def for_staff(self, outlet_id: uuid.UUID, delivery_id: uuid.UUID) -> PhotoView:
        d = await self.uow.session.scalar(
            select(Delivery).where(Delivery.id == delivery_id, Delivery.outlet_id == outlet_id)
        )
        if d is None:
            raise NotFoundError("Delivery not found")
        return await self._view(d, audit=True)

    # ------------------------------------------------------------ the customer (their own order only)
    async def for_customer(self, customer_id: uuid.UUID, order_id: uuid.UUID) -> list[PhotoView]:
        """Every attempt's photo of the customer's own order, newest attempt first (someone else's order: 404)."""
        owner = await self.uow.session.scalar(select(Order.customer_id).where(Order.id == order_id))
        if owner is None or owner != customer_id:
            raise NotFoundError("Order not found")
        rows = (
            await self.uow.session.scalars(
                select(Delivery)
                .where(Delivery.order_id == order_id, Delivery.photo_upload_id.is_not(None))
                .order_by(Delivery.attempt.desc())
            )
        ).all()
        return [await self._view(d, audit=False) for d in rows]

    # ------------------------------------------------------------ shared
    async def _view(self, d: Delivery, *, audit: bool) -> PhotoView:
        if d.photo_upload_id is None:
            raise NotFoundError("This delivery has no photo")
        upload = await self.uow.session.get(FileUpload, d.photo_upload_id, populate_existing=True)
        assert upload is not None  # noqa: S101 - FK
        if upload.state not in USABLE_STATES:
            return PhotoView(d.id, d.attempt, upload.state, None, None)
        served = served_object(upload)  # SAFETY: the clean derivative, never the original
        if audit:  # committed BEFORE the URL is handed out
            audit_sensitive_read(self.uow, self.actor, upload, via="delivery_photo")
            await self.uow.commit()
        ttl = self.settings.UPLOAD_DOWNLOAD_URL_TTL_S
        url = await self.storage.presign_get(upload.bucket, served.key, ttl, served.filename, served.content_type)
        return PhotoView(d.id, d.attempt, upload.state, url, datetime.now(UTC) + timedelta(seconds=ttl))


# ---------------------------------------------------------------------------------------------- retention
async def purge_due(
    session_factory: async_sessionmaker[AsyncSession], storage: StorageProvider, settings: Settings
) -> dict[str, Any]:
    """
    One run of delivery.photos_purge: delivery photos past retention (or never linked) lose their objects and become
    PURGED. Per batch: lock the rows (SKIP LOCKED), delete the objects, mark PURGED, commit. Idempotent: deleting a
    missing object is a no-op, so a crash between the deletes and the commit is finished by the next run.
    """
    purged = 0
    while True:
        async with session_factory() as session, session.begin():
            rows = (
                await session.execute(
                    DUE,
                    {
                        "orphan_h": settings.DELIVERY_PHOTO_ORPHAN_HOURS,
                        "days": settings.DELIVERY_PHOTO_RETENTION_DAYS,
                        "n": PURGE_BATCH,
                    },
                )
            ).all()
            if not rows:
                break
            for row in rows:
                await storage.delete(row.bucket, row.object_key)
                await storage.delete_prefix(row.bucket, derivatives_prefix(row.id))
            await session.execute(MARK_PURGED, {"ids": [r.id for r in rows]})
            purged += len(rows)
        if len(rows) < PURGE_BATCH:
            break
    if purged:
        log.info("delivery.photos_purged", count=purged)
    return {"purged": purged}
