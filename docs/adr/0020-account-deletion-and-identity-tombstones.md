# 0020. Account deletion: erase identity now, keep keyed-HMAC tombstones for abuse limits

* Status: Accepted · Date: 2026-10-20 · Phase 5a-1
* Code: `app/modules/customers/profile_service.py` (`delete_account`), `identity.py` (tombstones, linking),
  `app/modules/coupons/repository.py` (`_CUSTOMER_USAGE`, `active_uses`), `app/modules/coupons/engine.py`
  (`OrderHistoryProvider(customer_ids)`), migrations `0017` (tombstones) and `0018` (nullable phone, links)
* Tests: `tests/integration/test_customer_profile.py`, in particular
  `test_deletion_erases_identity_from_every_table` (scans EVERY text-like column of EVERY table for the old phone,
  email, name and address text; mutation-checked) and
  `test_reregistering_hits_the_tombstone_for_per_user_and_first_order_rules`

## Context
A customer can delete their account. Two goals pull in opposite directions:
* **Erasure:** personal data should leave the database promptly, not at some future cleanup job.
* **Abuse limits:** "first order only" and per-user coupon limits must not be resettable by delete + re-register
  with the same phone.

## Decision

### 1. Erase in the deletion transaction
Deletion requires re-authentication in the request (the password or a fresh REAUTH OTP) and refuses (409) while
the order or wallet ports report open orders or a balance. Then, in ONE transaction, in the lock order customer
row -> carts -> addresses:
1. **Tombstones:** for each identifier, HMAC(pepper[active key], "identity-tombstone" | PHONE/EMAIL | value), with
   its `key_id`.
2. **Carts** of the customer are deleted (lines cascade).
3. **Addresses** are HARD-deleted, including ones soft-deleted earlier.
4. **Sessions:** IP, user agent and device name of the live sessions are cleared, then every session is revoked
   (token_version bump).
5. **The customer row is scrubbed:** name "Deleted user"; phone, email, password hash and phone_verified_at NULL;
   diet preference and allergens cleared (there is no avatar column yet). `CHECK phone_present` allows a NULL phone
   only on a deleted row.

What stays: `id`, `deleted_at`, `status`, the tombstone hashes and `linked_customer_ids`. Nothing needs more: orders
did not exist before 5b, and since 5b each order carries its own snapshot of the name and the address (tested: an
order renders after the customer is deleted).

Sessions revoked BEFORE this deletion (older logins) keep their IP / user agent only until `retention.auth_sessions`
prunes dead sessions (30 days after expiry or revocation). OTP rows hold only HMACs. Coupon allowlist rows hold the
customer id, not the phone.

### 2. Tombstones and links
* **Key held outside the DB:** the HMAC key is the OTP pepper ring (`OTP_PEPPER_KEYS`). It lives in the secret
  store, NOT in the database, so a database dump alone cannot reverse a tombstone. That makes the tombstone
  **pseudonymous** data (re-identifiable with the key), not anonymous data.
* **Linking, by VERIFIED identifiers only** (5a-2 Part 0):
  * at registration, ONLY the phone proven by the REGISTER OTP; the optional registration email is not verified
    and never links;
  * on a contact change, the contact just proven by the CHANGE_CONTACT OTP (phone or email).
  * The identifier is hashed under EVERY configured key (rotation-safe) and looked up; matching deleted accounts go
    into `customers.linked_customer_ids`. An email will link at registration only once an email-verification flow
    exists.
  * **The link is silent:** no response, message or error ever tells the user they were linked (tested: the
    contact-change answer is identical with and without a link).
* **Retention:** tombstones are kept `IDENTITY_TOMBSTONE_RETENTION_MONTHS` (default 24), then pruned by the
  `retention.customer_identity_tombstones` job (PK range, batched, dry-run). After that a re-registration is a new
  identity. An account linked BEFORE the prune keeps its links: they are ids, not identity data. The 24 months is a
  product choice (abuse window vs keeping pseudonymous data); confirm it with the lawyer / CA question in section 3.
* **Per-user limits:** validate's usage statement (still ONE statement on every path, so the anti-enumeration query
  parity holds) and reserve's per-user check count uses of the customer AND its linked accounts.
* **First order:** `OrderHistoryProvider.prior_orders(customer_ids)` receives the customer and its linked
  accounts. Since 5b the real provider (`orders.ports.OrderHistory`) counts orders across them (not CANCELLED /
  REJECTED); tested with a delivered order of the deleted account.

### 3. What is NOT decided here
Whether erasure or financial-record retention wins for invoices and payment records (India's DPDP Act vs GST record
keeping, typically several years) is a question for a lawyer / CA, not for code. The design keeps the two
separate, so either answer is cheap:
* **Identity** lives in `customers` / `customer_addresses` and is erased now.
* **Financial records** (5b+) carry their own snapshot of what the invoice must show, so they can be retained, or
  redacted, without touching identity.
* **5b, explicitly:** `orders.customer_name`, `orders.address` and `orders.delivery_location` ARE that snapshot. A
  deletion (allowed only once every order is closed: the real `OrderPort` since 5b) leaves them in place, by design.
  If the answer to the question above is "redact after N years", that is a retention job over `orders`, not a
  change to account deletion.

Phase 12 keeps only what is left: backups (expire with the backup retention), logs (no PII by design: redaction
and masking tested), and later tables (support tickets, notification logs).

## Alternatives
* **Soft delete only, anonymize later (Phase 12):** rejected. It keeps PII for months for no business reason.
* **Plain sha256 of the phone as tombstone:** rejected. Phone numbers are a small space (about 10^10), so an
  unkeyed hash is reversible by brute force in hours.
* **Keep the phone and block re-registration:** rejected. It locks a person out of the service forever and still
  keeps PII.

## Consequences
* A support agent cannot look up a deleted customer by phone, by design.
* Rotating the pepper never breaks links (all keys are tried); removing a key from the ring does, so a key must be
  kept for as long as its tombstones should work.
