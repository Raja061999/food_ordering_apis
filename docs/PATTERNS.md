# Design patterns

Each pattern has a standalone demo (`examples/patterns/NN_name.py`), real usage in the app and a unit test.
Rows are completed as the pattern lands.

| # | Pattern | Intent | Demo | Real usage | Test |
|---|---|---|---|---|---|
| 1 | Singleton | One instance of an expensive shared resource per process | `examples/patterns/01_singleton.py` (thread-safe metaclass) | `app/core/container.py` (lifespan-scoped AppContainer: settings, engine, Redis), `app/messaging/producer.py` (one producer per worker) | `tests/unit/test_singleton.py` |
| 2 | Factory Method | Subclasses decide which product to create; shared creator logic stays put | `examples/patterns/02_factory_method.py` | `app/modules/notifications/senders.py` (**10a-1:** `NotificationSenderCreator.create_sender()` -> the channel's `BaseNotificationSender` on its own guarded provider, five creators (SMS, email, push, WhatsApp, in-app) in `CREATORS`; `creator_for(channel, container)` is all a caller knows; the shared creator logic `notify()` is the direct path for secret-bearing messages; the channel consumers get their sender from it too); Phase 11: `ReportGeneratorCreator` | `tests/unit/test_pattern_demos.py`, `tests/unit/test_notification_senders.py` |
| 3 | Abstract Factory | Create a consistent family of related objects | `examples/patterns/03_abstract_factory.py` | **6a:** `app/infra/factory.py` (`InfraFactory`: `LocalInfraFactory` = mock / disabled / Razorpay TEST gateway + dev-mailbox SMS / email + S3 on SeaweedFS; `CloudInfraFactory` = Razorpay / disabled + no notification provider yet (NoProvider: SKIPPED) + AWS S3; **10a-1:** `notification_providers()` per family (local: the simulated provider for four channels + the inbox); chosen by `INFRA_FAMILY` (prod: cloud); Settings refuse a member outside its family) | `tests/unit/test_razorpay_adapter.py::test_infra_families_build_matching_adapters`, `::test_settings_refuse_a_mismatched_family`, `tests/unit/test_pattern_demos.py` |
| 4 | Builder (+ Director) | Assemble a complex object step by step; freeze it once; refuse an incomplete one | `examples/patterns/04_builder.py` | `app/modules/orders/builder.py` (`OrderBuilder`, 5b: the placed-order snapshot from the saga's frozen inputs, `IncompleteOrderError`; 7c: `OrderDirector.build_pos_order` (a counter order, born CONFIRMED, no address / saga / payment yet)); `app/modules/invoices/builder.py` (7c-2: `InvoiceBuilder` collects order lines + fees, seller, payments, number; `check()` refuses totals that do not add up BEFORE a number is taken; `InvoiceDirector.counter_sale` / `.online_order`, ADR 0032); `app/pricing/builder.py` (`PriceBreakdownBuilder`: six pipeline steps fill it, `build()` names every missing step; `PriceDirector`: run pipeline -> hash -> build, ADR 0018) | `tests/unit/test_pricing_rules.py::test_build_rejects_an_incomplete_breakdown`, `tests/unit/test_checkout_units.py::test_builder_refuses_an_incomplete_order`, `tests/unit/test_pattern_demos_core.py::test_04_builder...` |
| 5 | Adapter | Wrap a vendor API behind the interface the app needs | `examples/patterns/05_adapter.py` | `app/modules/payments/razorpay.py` (6a: `RazorpayGateway`: Razorpay orders / payments / refunds -> the `PaymentGateway` port, vendor errors -> unavailable / rejected, idempotent order creation and refunds); `app/modules/payments/gateway.py` (`MockGateway` behind the same port, 5b-2); `app/core/storage.py` (`S3StorageProvider`: aioboto3 -> `StorageProvider`, botocore errors -> `StorageError` / `UploadGoneError` / `InvalidPartsError`); `app/core/scanner.py` (`ClamAvScanner`: clamd INSTREAM wire protocol -> `VirusScanner`) | `tests/integration/test_media.py`, `tests/unit/test_media_processing_units.py`, `tests/unit/test_pattern_demos_core.py::test_05_adapter...` |
| 6 | Facade | One entry point for a multi-step use case | `examples/patterns/06_facade.py` | `app/modules/orders/changes.py` (`OrderChangeService`, 5c: preview / modify / cancel over the state machine, repricer, coupons, stock port, revisions, outbox and idempotency store, in one lock order); `app/modules/checkout/facade.py` (`CheckoutFacade`, 5b: idempotency store + Redis lock + pricing + validation chain + saga behind one `checkout()`); `app/modules/media/facade.py` (`FileUploadFacade`: init / resume / complete / abort / streamed fallback across S3, Postgres, rules, state machine, with compensation) ; **9a:** `app/modules/delivery/facade.py` (`DeliveryFacade`, SPEC's named facade: rider shift / position / offers / pickup / deliver / fail, rider profiles + KYC, the dispatcher board, commands, confirm, reattempt; one UoW per request, audited manager / dispatcher writes) | `tests/integration/test_checkout.py`, `tests/integration/test_media.py`, `tests/integration/test_delivery.py`, `tests/unit/test_pattern_demos_core.py::test_06_facade...` |
| 7 | Decorator | Add behaviour around a component without changing it; stack wrappers in a chosen order | `examples/patterns/07_decorator.py` (price steps stacked; the order is a list) | **Pricing (5a-2):** `app/pricing/calculators.py` (`BasePriceCalculator` / `PriceStep`: LineSubtotals -> Coupon -> PackagingFee -> DeliveryFee -> Tax -> Totals, each `require()`s the steps it reads), the order ONLY in `app/pricing/pipeline.py` (ADR 0018). Function decorators: `app/modules/rbac/dependencies.py` (`@require_permissions`), `app/modules/audit/decorator.py` (`@audit_log`: before/after + atomic commit), `app/common/retry.py` (`@retry_on_conflict`) | `tests/unit/test_pricing_rules.py` (order, misordered pipeline fails), `tests/unit/test_pattern_demos_core.py::test_07_decorator...`, `tests/unit/test_admin_route_permissions.py`, `tests/integration/test_rbac.py` |
| 8 | Composite | Treat a tree of containers and leaves uniformly | `examples/patterns/08_composite.py` | `app/modules/catalog/composite.py` (`MenuNode`: `CategoryNode` / `ProductNode` / `ComboNode` / `ProductSummaryNode`; "from ₹X", availability and counts roll up; combo = own price + saving) | `tests/unit/test_composite.py`, `tests/unit/test_pattern_demos_core.py::test_08_composite...` |
| 9 | Proxy | Stand-in that controls access to the real subject (here: caching) | `examples/patterns/09_proxy.py` | `app/modules/rbac/cache.py` (`PermissionCacheProxy`), `app/modules/catalog/cache.py` (`CachedProductRepository` in front of `ProductReadRepository`: cache-aside, TTL jitter, single-flight, negative caching, version-bump invalidation, fail-open), `app/modules/flags/service.py` (`FlagService`: local, always-available stand-in for the flag store, an immutable in-process snapshot refreshed in the background; 0 I/O per evaluation), `app/modules/coupons/cache.py` (`CachedCouponList`: public coupon list, version bump on every coupon admin write), `app/modules/media/proxy.py` (`ProtectedStorageProxy`: ownership/permission + state check before minting a presigned GET or opening a ranged stream) | `tests/unit/test_permission_cache.py`, `tests/unit/test_catalog_cache.py`, `tests/integration/test_media.py`, `tests/unit/test_pattern_demos_core.py::test_09_proxy...` |
| 10 | Iterator | Traverse a sequence without exposing how it is produced | `examples/patterns/10_iterator.py` | `app/modules/media/chunks.py` (`ChunkIterator`: request-body chunks -> fixed 10 MB multipart parts with a byte budget; part plan) | `tests/unit/test_media_units.py`, `tests/unit/test_pattern_demos_core.py::test_10_iterator...` |
| 11 | Observer | Publishers emit events; subscribers react without coupling | `examples/patterns/11_observer.py` | `app/common/events/bus.py` (`EventBus` on the container); `CatalogChanged` published after commit by outlet/catalog writes, `CatalogCacheInvalidator` bumps versions (`modules/catalog/listeners.py`). Cross-process flag refresh (3c-2): `FlagService` subscribes to the `{env}:flag:changed` pub/sub nudge (state always reloaded from Postgres). **Live streams (7b):** `app/live/hub.py` (`LiveHub`: ONE PSUBSCRIBE per API process; the `live-relay` consumer publishes, every process feeds its own WebSockets; fire-and-forget, the snapshot repairs gaps, ADR 0030). Cross-process (3b-2): domain events via the transactional outbox -> Kafka -> consumers (`FilesProcessedListener` re-publishes on the worker's EventBus). In-process vs Kafka observers: see the bus docstring | `tests/unit/test_catalog_cache.py::test_version_bump_invalidates_global_and_outlet`, `tests/unit/test_pattern_demos_core.py::test_11_observer...` |
| 12 | Strategy | One interface, interchangeable algorithms chosen at runtime from data/settings | `examples/patterns/12_strategy.py` (coupon discounts selected from the coupon row; GST split selected from outlet vs customer state) | `app/modules/coupons/engine.py`: `DiscountStrategy` -> `PercentStrategy` (basis points, cap), `FlatStrategy`, `FreeDeliveryStrategy`, `BogoStrategy`, picked by `coupons.type` via `STRATEGIES`; `RoundingStrategy` (`HalfUpRounding` / `HalfEvenRounding`, **chosen at runtime by the feature flag `coupon.rounding_v2`**, evaluated once per cart at validate; the name is recorded and reused by reserve, never re-evaluated). Tax: the place-of-supply rule is a setting (`PLACE_OF_SUPPLY_RULE`) read by `pricing/tax.place_of_supply` (ADR 0019). **Chef auto-assign (7a):** `app/modules/kitchen/assignment.py` (`ChefAssignmentStrategy` -> `LeastLoadStrategy` (default) / `SkillMatchStrategy`, chosen by `KITCHEN_ASSIGN_STRATEGY`; a read-only hint, ADR 0029). **Rider allocation (9a):** `app/modules/delivery/strategies.py` (`RiderAssignmentStrategy` -> `NearestStrategy` (PostGIS KNN) / `LeastLoadStrategy` / `ManualStrategy`, chosen by `DELIVERY_ASSIGN_STRATEGY`; one candidate statement, the ORDER BY differs; a read-only hint, ADR 0040); **8a:** `app/modules/inventory/strategies.py`: `DeductionStrategy` -> `FefoStrategy` (use-by date, undated last) / `FifoStrategy` (receipt), chosen by the ITEM's `deduction_rule` via `STRATEGIES` (Hypothesis property: a plan is a prefix of the rule's order, takes exactly the quantity) | `tests/unit/test_pattern_demos.py`, `tests/unit/test_coupon_engine.py` (per strategy + Hypothesis money invariants) |
| 14 | State | Behaviour depends on the object's state; transitions are explicit | `examples/patterns/14_state.py` | **Deliveries (9a):** `app/modules/delivery/states.py` (`DeliveryState` per UNASSIGNED / OFFERED / ACCEPTED / PICKED_UP / DELIVERED / FAILED / CANCELLED, edges in `static_data/delivery.DELIVERY_TRANSITIONS`, `DeliveryStateMachine` = the only writer: row lock + CAS on status and version; an architecture test pins it). **POS bills (7c-1, 7c-2):** `app/modules/pos/states.py` (`BILL_TRANSITIONS` OPEN / HELD / SENT / PAID / VOID enforced by `move()`, `require_editable`; the only writer of `pos_bills.status`, an architecture test pins it). **KOTs (7a):** `app/modules/kitchen/states.py` (`KotState` per QUEUED / IN_PROGRESS / DONE / VOID, edges in `static_data/kitchen.KOT_TRANSITIONS`, `KotStateMachine` = the ONLY writer of `kots.status`: row lock + CAS on status AND version; the order follows its tickets via the pure `kitchen.tickets.kitchen_targets`). **Orders (5c):** `app/modules/orders/states.py` (one `OrderState` per status: `allowed_transitions` from `static_data/order_status.ORDER_TRANSITIONS`, `can_customer_modify` / `can_customer_cancel` True ONLY in `PendingState`, entry values; `OrderStateMachine` = the ONLY writer of `orders.status` after placement: row lock + compare-and-set on status AND version + history row); `app/modules/checkout/states.py` (5b: one class per checkout saga state; 5b-2 adds PAYMENT_PENDING (parked: left by an event, not a step) and PAYMENT_CAPTURED (forward-only), `advance()` = the one step leaving it; edges in `static_data/checkout.SAGA_TRANSITIONS`, enforced by the runner); `app/modules/media/states.py` (`UploadState` per FileUpload state; transition table in `common/static_data/upload_states.py`) | `tests/unit/test_order_units.py` (one class per status; the one-writer architecture test), `tests/unit/test_kitchen_units.py` (7a: KOT table, its one writer, the order-follows-kitchen property), `tests/integration/test_order_concurrency.py` (modify vs outlet confirm: compare-and-set; mutation-checked), `tests/unit/test_checkout_units.py`, `tests/integration/test_checkout_saga.py`, `tests/unit/test_media_units.py`, `tests/unit/test_pattern_demos_core.py::test_14_state...` |
| 15 | Template Method | Fixed algorithm skeleton, steps overridden by subclasses | `examples/patterns/15_template_method.py` | **10a-1:** `app/modules/notifications/senders.py` (`BaseNotificationSender.deliver`: validate -> render -> send -> log; channels fill in `validate()` / `shape()`; the outcome mapping and the attempt-guarded log write are written once); `app/messaging/base_consumer.py` (deserialize -> schema check -> consume, with retry/DLQ routing) and `app/messaging/idempotent.py` (`IdempotentDbConsumer`: dedupe -> prepare (no tx) -> [marker -> ordering -> apply] -> after_commit, ADR 0015); `app/modules/media/pipeline.py` (`BaseUploadPipeline`: claim -> verify_signature -> digest_and_scan -> post_process hook -> finish/reject; `ProductImagePipeline`, `DefaultPipeline`); `app/live/session.py` (7b: `serve_live`: Origin -> accept -> auth frame -> feed.authorize -> caps -> snapshot -> send / receive / tick (re-auth, resync, expiry) -> close code; each stream's `LiveFeed` is a Strategy: `KitchenFeed`, `OrderStatusFeed`) | `tests/unit/test_notification_senders.py` (every provider outcome -> one state), `tests/unit/test_messaging.py`, `tests/integration/test_media_pipeline.py`, `tests/unit/test_pattern_demos_core.py::test_15_template_method...` |
| - | Chain of Responsibility (bonus) | Each handler checks one rule and passes on, or stops the request | | `app/modules/checkout/validation.py` (5b: `CartHasItems -> CheckoutReady -> PriceUnchanged -> PaymentMethodAvailable -> CodWithinLimit` (5c), before anything is written); the coupon chain's named subset `post_redemption_chain()` (5c: Outlet -> MinOrder -> Scope, for a coupon the order already redeemed); `app/modules/coupons/engine.py` (`EligibilityHandler`: Active -> Allowlist -> Outlet -> ValidityWindow -> MinOrder -> Scope -> TotalLimit -> PerUserLimit -> FirstOrder; the uniform (anti-enumeration) checks are FIRST so no specific reason leaks; `default_chain()`) | `tests/unit/test_coupon_engine.py` (each handler, chain order), `tests/integration/test_checkout.py::test_refusals_write_nothing` |
| - | Circuit Breaker (resilience) | Fail fast on a dependency that keeps failing; probe after a cool-down | | `app/core/resilience.py` (`CircuitBreaker`) + `GuardedScanner` (breaker + timeout around any scanner) + `GuardedGateway` (5b-2: breaker + timeout around the payment provider, one per process; "kill the payment mock -> breaker opens -> saga compensates") + **10a-1:** `GuardedProvider` (one per notification channel per process; the direct OTP path fails fast once the SMS breaker is open) | `tests/unit/test_media_processing_units.py`, `tests/integration/test_checkout_online.py::test_provider_down_compensates_and_the_breaker_opens` |
| - | Bulkhead (resilience) | Isolate a dependency's failures in their own compartment so the others keep working | | **10a-1:** one Kafka consumer group per notification channel (`app/modules/notifications/consumer.py`: `notify-sms`, `notify-email`, ...; each with its own retry-tier groups) + per channel per process a bounded semaphore with a bounded wait, its own breaker and timeout (`providers.GuardedProvider`); `NOTIFICATION_CHANNELS` moves a channel to its own process; ADR 0048 | `tests/integration/test_notifications_kafka.py::test_a_slow_sms_provider_never_holds_back_email`, `tests/unit/test_notification_senders.py::test_the_bulkhead_refuses_a_call_it_cannot_seat_within_one_timeout` |
| - | Double-entry ledger (finance) | Every money movement is an immutable entry whose lines sum to 0; balances are derived and verified | | `app/modules/wallet/ledger.py` (6b: `Ledger.post`: one entry + two lines + the stored customer balance under its row lock; append-only + balanced enforced by DB triggers; system accounts never locked), `wallet/reconciliation.py` (daily verification), ADR 0028 | `tests/integration/test_wallet_ledger.py` (DB rules attacked with SQL, 50 concurrent debits, Hypothesis property; mutation-checked) |
| - | Maker-checker (four eyes) | A money-moving staff action needs a second, different person | | `app/modules/wallet/adjustments.py` (6b: request / approve / reject, audited; CHECK `four_eyes` in the DB) | `tests/integration/test_wallet.py::test_adjustments_need_a_second_person` |
| - | Transactional Outbox | Event + state change in one transaction; publish later | | `app/messaging/outbox.py`, `app/messaging/outbox_publisher.py` (ADR 0009) | `tests/integration/test_outbox_kafka.py` |
| - | Saga (orchestrated, distributed systems) | Multi-step business transaction with per-step compensation instead of one long transaction | | `app/modules/checkout/saga.py` (`CheckoutSagaRunner`: one step per transaction, saga row `FOR UPDATE`, resumable by a same-key retry or the `checkout.resume_sagas` job, transient retries logged), `states.py` (compensation releases coupon + stock), ADR 0011; Idempotency-Key store in the saga's transaction (ADR 0021) | `tests/integration/test_checkout_saga.py` (crash before / after every commit x retry / recovery, compensation, deadlines, races; mutation-checked) |
| - | Leader election + fencing token (distributed systems) | One active instance among replicas; a stale leader's writes are rejected | | `app/scheduler/leader.py` (`LeaderLock`: session advisory lock on a dedicated connection, `idle_session_timeout` + heartbeat, epoch bumped on acquisition; `holding()` for per-job locks), `app/scheduler/runs.py` (fenced INSERT/UPDATE: UNIQUE slot + current epoch), ADR 0016 | `tests/integration/test_scheduler_leader.py` (kill -9, SIGSTOP, black hole), `tests/integration/test_scheduler_runs.py` (two leaders, stale epoch; mutation-checked) |
| 12 | Strategy (scheduling, retention) | | | `app/scheduler/schedules.py` (`Every` with deterministic jitter, `DailyAt` UTC), `app/retention/policies.py` (`PkRange`, `ScopedPk`, `TidRange`, `AuthSessions`: one victim-finding strategy per table shape, one pruner loop) | `tests/unit/test_scheduler_schedules.py`, `tests/integration/test_retention.py` |
| 13 | Command | An action as an object: logged with what it changed, audited, undoable from that record | | **Kitchen (7a):** `app/modules/kitchen/commands.py` (`KitchenCommand`: `AssignChef` / `RevokeChef` with `execute()` -> before / after and `undo()` (only while the ticket still shows the command's result, only once: row lock + `uq_command_log_undoes`); the invoker `KitchenCommandService` writes `command_log` + the audit row in one transaction, ADR 0029). **POS (7c-1):** `app/modules/pos/commands.py` (`PosCommand`: AddItem, RemoveItem, ChangeQty, ApplyDiscount, HoldBill, ResumeBill, VoidBill (never undone); invoker `PosService.run` / LIFO `undo_last`: bill row lock + command_log + audit in one transaction; every command bumps the bill's version, ADR 0031). **Dispatch (9a):** `app/modules/delivery/commands.py` (`DispatchCommand`: `AssignRider` / `ReassignRider` / `RevokeRider` with undo; invoker `DispatchCommandService`: command_log (target = delivery) + audit in one transaction; rider capacity under the rider row lock, ADR 0040) | `tests/integration/test_kitchen.py::test_assign_revoke_and_undo_are_commands_with_a_log` (mutation-checked), `tests/unit/test_kitchen_units.py::test_every_strategy_and_command_is_registered` |
| - | Memento | Capture an object's state without exposing it, so it can be kept / compared later | | `app/modules/orders/revisions.py` (5c: `OrderMemento.capture` = the order BEFORE each modification, stored by the caretaker `RevisionHistory` as `order_revisions` row n; the diff is computed from two states, ADR 0025) | `tests/integration/test_order_changes.py::test_cod_preview_modify_revisions_cancel`, `tests/unit/test_order_units.py::test_revision_diff...` |

## Singleton: why not a module-level global

```mermaid
sequenceDiagram
    participant U as uvicorn worker
    participant L as lifespan
    participant C as AppContainer
    participant R as request
    U->>L: startup
    L->>C: create(settings) — engine, profiler, redis (no I/O)
    L-->>U: yield {"container": C}
    U->>R: scope["state"]["container"] = C (per request)
    U->>L: shutdown
    L->>C: close() — redis.aclose(), engine.dispose()
```

Import-time globals open connections on import, have no shutdown hook, leak state between tests and are unsafe
across `fork()`. The lifespan gives one instance per worker with a clear create/use/dispose lifecycle.

## Factory Method

```mermaid
classDiagram
    class NotificationSenderCreator { <<abstract>> +create_sender() BaseNotificationSender +notify(destination, body, event) }
    class BaseNotificationSender { <<abstract>> +deliver(Outgoing) SendOutcome #validate() #shape() #send() #log() }
    NotificationSenderCreator <|-- SmsCreator
    NotificationSenderCreator <|-- EmailCreator
    NotificationSenderCreator <|-- PushCreator
    NotificationSenderCreator <|-- WhatsAppCreator
    NotificationSenderCreator <|-- InAppCreator
    NotificationSenderCreator ..> BaseNotificationSender : creates (on the channel's GuardedProvider)
    BaseNotificationSender <|-- SmsSender
    BaseNotificationSender <|-- EmailSender
    BaseNotificationSender <|-- PushSender
    SmsSender <|-- WhatsAppSender
    BaseNotificationSender <|-- InAppSender
```
10a-1 (ADR 0048): the creator (Factory Method) builds the channel's sender; the sender's `deliver()` (Template Method)
is validate -> render -> send -> log. The queued path (a channel consumer) and the direct path (`notify()`, OTP and
invites only) run the same `deliver()`.

## Abstract Factory

```mermaid
classDiagram
    class InfraFactory { <<abstract>> +payment_gateway() +sms() +email() +storage() }
    InfraFactory <|-- LocalInfraFactory
    InfraFactory <|-- AwsInfraFactory
    LocalInfraFactory ..> MockGateway
    LocalInfraFactory ..> ConsoleSms
    AwsInfraFactory ..> RazorpayGateway
    AwsInfraFactory ..> SnsSms
```

## Template Method: BaseKafkaConsumer

```mermaid
flowchart LR
    A[record] --> B{deserialize}
    B -- poison --> DLQ[.dlq]
    B --> C{is_duplicate?}
    C -- yes --> K[skip]
    C -- no --> D[handle]
    D -- ok --> E[mark_processed] --> F[commit offset]
    D -- NonRetryableError --> DLQ
    D -- other error --> G{attempts left?}
    G -- yes --> R[.retry.5s / .1m / .10m]
    G -- no --> DLQ
```

## Strategy: coupon discounts

```mermaid
classDiagram
    class CouponEngine { +evaluate_stack(cart, rules, customer) StackResult }
    class DiscountStrategy { <<abstract>> +compute(rule, line_bases, delivery_fee, rounding) StrategyOutcome }
    class RoundingStrategy { <<protocol>> +name +divide(n, d) int }
    CouponEngine ..> DiscountStrategy : STRATEGIES[rule.type]
    CouponEngine ..> RoundingStrategy
    DiscountStrategy <|-- PercentStrategy
    DiscountStrategy <|-- FlatStrategy
    DiscountStrategy <|-- FreeDeliveryStrategy
    DiscountStrategy <|-- BogoStrategy
    RoundingStrategy <|.. HalfUpRounding
```

The engine never branches on the coupon type: it looks the strategy up by `coupons.type`. Each strategy returns
`item_discount_paise` + per-line weights + `delivery_discount_paise`; the engine caps, allocates (largest
remainder) and stacks. Adding a type = a new class + a `STRATEGIES` entry + a value in the `type` CHECK constraint.

## Chain of Responsibility: coupon eligibility

```mermaid
flowchart LR
    A[Active] --> B[Allowlist] --> C[Outlet] --> D[ValidityWindow] --> E[MinOrder] --> F[Scope] --> G[TotalLimit] --> H[PerUserLimit] --> I[FirstOrder] --> OK((eligible))
    A -. INACTIVE .-> U[COUPON_INVALID]
    B -. NOT_ALLOWLISTED .-> U
    C -. WRONG_OUTLET .-> U
    D -. NOT_YET_VALID .-> U
    D -. EXPIRED .-> S[specific reason]
    E -. MIN_ORDER .-> S
    F -. NO_ELIGIBLE_ITEMS .-> S
    G -. USAGE_LIMIT_REACHED .-> S
    H -. PER_USER_LIMIT .-> S
    I -. FIRST_ORDER_ONLY .-> S
```

Order is a security property: the checks that must answer uniformly (`COUPON_INVALID`) run first, so a coupon the
customer cannot use never reveals a specific reason (e.g. "expired" would confirm that a targeted code exists).

## Strategy chosen by a feature flag (3c-2)

```mermaid
sequenceDiagram
    participant V as validate (per cart)
    participant F as FlagService (in-process snapshot)
    participant E as CouponEngine
    participant R as reserve (checkout)
    V->>F: evaluate("coupon.rounding_v2", customer)  [0 I/O]
    F-->>V: ON -> HalfEvenRounding / OFF -> HalfUpRounding
    V->>E: CouponEngine(rounding)
    E-->>V: amounts + rounding_strategy="half_even" | "half_up"
    V-->>R: (client sends back the validated result at checkout)
    R->>R: store amounts + the RECORDED strategy name (never asks the flag again)
```

The strategy is selected once per business decision and the selection is recorded with its outcome. Re-evaluating
later (at reserve, at refund) would let a flag ramp change an amount the customer already saw.

## Decorator + Builder: the pricing engine (5a-2)
```
PricingEngine.price(snapshot)                       # pure: no I/O, ints only (architecture test)
  PriceDirector.construct
    TotalsStep(TaxStep(DeliveryFeeStep(PackagingFeeStep(CouponStep(LineSubtotalsStep(StartCalculator()))))))
      .calculate(snapshot) -> PriceBreakdownBuilder   # each step: inner first, then write its part
    builder.build(pricing_hash(...))                  # IncompleteBreakdownError if any step never ran
```
- **Why Decorator and not a list of functions?** Each step has the same interface as the whole calculator, so a
  partial pipeline is still a calculator (tests price with a step removed and expect `build()` to refuse it).
- **Why the order is data:** `pipeline.PIPELINE` is a tuple. The order is a business rule (coupon before fees, tax
  after every discount), reviewed in one line, not hidden in call sites.
- **Why a Builder:** six steps write ~20 fields; the frozen `PriceBreakdown` is created once, so nobody can read a
  half-priced cart, and a forgotten step is an exception instead of a silent zero.
- **Interview angle:** "how would you add a wallet?" -> a `WalletStep` after `TotalsStep` setting
  `wallet_applied_paise`; no other step changes.

## State + Memento + Facade: order modify / cancel (5c)
```
OrderChangeService.modify(customer, order, key, body)            # Facade: ONE transaction, fixed lock order
  OrderStateMachine.lock(order)          -> FOR UPDATE + DB clock   # the order row first
  key re-checked under the lock          -> replay                 # 20 same-key calls: applied once
  state_of(order).can_customer_modify    -> PendingState only      # State: the rule lives in the class
  OrderRepricer.price(...)               -> PricingSnapshot with LOCKED prices -> the same pure PricingEngine
  RevisionHistory.store(OrderMemento.capture(order))               # Memento: BEFORE the row changes
  lines replaced; StockPort.replace(old, new); order UPDATE ... WHERE version = seen (CAS)
  coupon row LAST: adjust (same use) | release (dropped)          # post-redemption coupon mode
cancel -> OrderStateMachine.transition(PENDING -> CANCELLED)       # the ONE status writer (CAS + history row)
```
- **Why State for orders:** "may the customer change this?" is a property of the status, not an if in every
  endpoint. `can_customer_modify` is True only in `PendingState`, the allowed edges come from one table, and one
  machine writes the status (an architecture test greps the app for any other writer).
- **Why Memento:** the order row stays the ONE current state that the outlet, invoices and refunds read. History is
  opaque snapshots taken by the order's own code and kept by a caretaker that never interprets them; the diff is
  computed from two states, so it cannot drift from them.
- **Interview angle:** "two tabs modify the same order" -> both carry `expected_order_version`; the row lock
  serializes them and the second gets 409 STALE_VERSION. "The outlet accepts it at the same moment" -> the
  compare-and-set on (status, version) means a modify never lands on a confirmed order (tested 20x, mutation-checked).

## Command + Strategy + State: the kitchen (7a)
```
accept (staff)  -> OrderStateMachine: PENDING -> CONFIRMED (CAS) + outbox OrderConfirmed       # one transaction
kitchen-kot consumer (IdempotentDbConsumer, COMMUTATIVE + DB-state gate)
  lock order -> still CONFIRMED / PREPARING?          no -> nothing (cancelled before we got here)
  route_lines: product -> category -> MAIN            (inactive / unknown station -> MAIN)
  per station: advisory lock (outlet, day) -> max + 1 -> INSERT kot + lines      # gap-free numbers
               ChefAssignmentStrategy.pick()          # Strategy: least_load | skill_match (a hint)
chef: claim  -> FOR UPDATE SKIP LOCKED LIMIT 1        # two chefs never get the same ticket, nobody waits
      start / done -> lock ORDER, then KOT -> KotStateMachine (CAS) -> kitchen_targets() -> order PREPARING / READY
manager: AssignChef / RevokeChef (Command) -> command_log {before, after} + audit -> undo() while still true
```
- **Why Command for assign / revoke:** the manager's action needs a record that says exactly what changed (to show,
  audit and UNDO later). As an object with `execute()` / `undo()` it carries its own inverse; the invoker writes the
  log and the audit row in the same transaction; undo refuses when the world moved on (the ticket's chef changed, it
  closed) instead of blindly reverting.
- **Why Strategy for auto-assign:** "who cooks this?" differs per kitchen and will grow (shift rosters, capacity in
  7b). The ticket code asks a strategy and never knows the rule; a new rule is one class in a registry.
- **Why State for tickets:** a DONE ticket cannot be voided, a VOID one cannot be started; the rules sit in one table
  and one machine writes the status (architecture test). The order follows its tickets through a PURE function, so
  the rule is property-tested against the order's own table (every step it proposes is a legal edge).
- **Interview angle:** "why SKIP LOCKED and not plain FOR UPDATE?" -> both are correct (Postgres re-checks a row it
  waited for and moves on), but with plain FOR UPDATE every chef queues behind whoever holds the head of the queue:
  claims become serial. SKIP LOCKED takes the next free ticket at once (tested by holding a ticket in an open
  transaction; the plain-FOR-UPDATE mutant first survived the 24-claim race, story 36). "Why an advisory lock and not a sequence for KOT numbers?" -> a sequence leaves a gap
  on every rollback; the lock + max + 1 in the creating transaction gives 1, 2, 3 ... (tested with rollbacks).

## Observer across processes + Template Method / Strategy: live streams (7b)
```
chef starts a ticket (API process B) -> outbox KotStarted -> Kafka foodapp.kot.events.v1
live-relay (consumer, own process)   -> PUBLISH food:{env}:live:kitchen:{outlet} {event, aggregate_id, version, data}
every API process: LiveHub (ONE PSUBSCRIBE food:{env}:live:*) -> dispatch to ITS sockets of that outlet
  socket mailbox: drop version <= last seen (stale / duplicate), bounded buffer (overflow -> close 1013)
serve_live (Template Method): Origin -> accept -> {"type":"auth"} -> feed.authorize -> snapshot -> live + resync
LiveFeed (Strategy): KitchenFeed (kot:read at the outlet, ?station=) | OrderStatusFeed (the order's customer only)
```
- **Why pub/sub and not Kafka in each API process:** a consumer group hands each event to ONE member, but every API
  process must see every event; one group per process is churn on every deploy. Pub/sub is "whoever listens now";
  it may lose a frame, which is fine because the frame is not the truth: the snapshot (Postgres) is.
- **Why versions + snapshots:** at-least-once relays and reconnects deliver duplicates and old frames. Dropping
  anything not newer than what the screen shows makes delivery order irrelevant, and the periodic / post-gap snapshot
  makes losses irrelevant. "Exactly once" is not needed when the client state is idempotent.
- **Interview angle:** "a KDS screen on server A, the chef's tap on server B" -> outbox -> Kafka -> one relay -> Redis
  pub/sub -> every API process; tested with two app instances on one Redis. "What if Redis dies?" -> the screens
  get `degraded` and fall back to 5-second snapshots from Postgres; nothing is lost because nothing was stored there.

## One predicate in the database; a monotonic stage as the dedupe: expiry (8c-2)
```
inventory_batch_expired(expires_on, outlet) = expires_on < outlet_local_date(outlet)    -- use-by inclusive, DB clock
holds / cooking / transfers / receiving / the watch / valuation / suggestions  -> all call it
expiry_alert_stage  NONE --SOON (within the item's window)--> SOON --EXPIRED--> EXPIRED   (never back; trigger)
```
- **Why:** a rule every reader needs ("is this batch still usable?") lived nowhere, so FEFO sold expired stock first.
  One SQL function means one answer in every statement, in the outlet's own time zone, on the DB clock. The stage
  column is the job's idempotency key: `UPDATE ... WHERE stage < target RETURNING` + the outbox row in one
  transaction is exactly-once per stage with no separate dedupe table.
- **Strategy reuse:** `ExpiredBatches` (BY_RULE / EXCLUDE / LAST_RESORT) chooses how a deduction treats expired
  batches; `DeductionStrategy.plan(last=...)` orders the last-resort batches after every usable one.
- **Interview angle:** alert-only is safe ONLY because the sell path already refuses expired stock; a job that "fixes"
  data (auto write-off) would hide theft and errors a person should see.

## State machine + four eyes above a limit: stock counts (8c-1)
```
OPEN (blind: lines counted, each keeps the system qty of that moment) --submit--> SUBMITTED (variances shown)
  --post (counted - system applied to TODAY's stock; above Rs 2,000 or unknown cost: NOT the opener / counters /
          submitter)--> POSTED                  OPEN | SUBMITTED --cancel--> CANCELLED (nothing was applied)
```
- **Why:** `CountLifecycle` (like `PoLifecycle` / `TransferLifecycle`) + the count's row lock: posted once, never
  after a cancel, lines frozen at submit. Counters hold the row FOR SHARE, the submitter waits FOR UPDATE.
- **Interview angle:** "no freezing" by storing the system quantity per line when it is counted, so posting applies a
  delta instead of overwriting what moved meanwhile; four eyes scaled to the value at stake (unknown cost = unbounded).

## State machine, not a saga: stock transfers (8b-2)
```
source: dispatch (stock out by rule; portions keep use-by, arrival, cost share) --> IN_TRANSIT
destination: receive (new batches; short = TRANSIT_LOSS of the source)        --> RECEIVED
source: cancel (portions back into their original batches)                    --> CANCELLED
```
- **Why not a saga:** every step is one local transaction in one database, and the "undo" (cancel) is a person's
  later decision, not an automatic compensation. `TransferLifecycle` (like `PoLifecycle`) + the transfer's row lock
  make "received" and "cancelled" mutually exclusive. The checkout saga (5b) stays the project's saga.
- **Interview angle:** value conserved across outlets with integer rounding (before-minus-after value per batch); what
  is short is what would have gone last; a duplicate dispatch must check its key BEFORE the stock.

## State machine (table-driven) + four eyes: purchase orders (8b-1)
```
DRAFT --submit (purchase:manage)--> SUBMITTED --approve / reject (purchase:approve, NOT the creator / submitter)-->
APPROVED --GRN--> PARTIALLY_RECEIVED --GRN--> RECEIVED          (CLOSED: short accepted; CANCELLED: before goods)
```
- **Why a table:** `PO_TRANSITIONS` is the only list of legal moves and `PoLifecycle.move()` the only place a status
  changes, so no route can receive into an unapproved order or cancel one that has goods; a unit test walks the graph
  ("remove APPROVED: nothing that takes goods is reachable").
- **Four eyes twice:** the service refuses (403 PURCHASE_SELF_APPROVAL) and a DB CHECK backs it, as for wallet
  adjustments: a bug or a direct write cannot let one person order and approve.
- **Interview angle:** an idempotent GRN whose own row is the key record; lock order order -> stock rows, so goods in
  never deadlock with checkouts; prices per pack and a batch's total cost (no per-gram rounding).

## Port + Adapter (stock) + Strategy (FEFO / FIFO): inventory (8a)
```
checkout ReserveStock / counter send -> StockPort.reserve(key, outlet, lines)        # was NoStockTracking until 8a
  InventoryStockPort: recipes (ONE statement) -> stock rows FOR UPDATE (item-id order) -> available? -> hold + ledger
modify / cancel / reject / void -> StockPort.replace(order, old, new) -> the hold follows (cooking started: consume)
OrderStatusChanged(PREPARING) -> inventory-deduct consumer -> consume: hold -> STRATEGIES[item.rule].plan(batches)
```
- **Why a port:** the saga (5b), modify / cancel (5c), the outlet (7a) and the POS (7c) were written against
  `StockPort` with a do-nothing adapter. 8a swapped the adapter returned by `stock_port()`; none of those callers
  changed (only the counter's send, which had no hold at all).
- **Why Strategy:** chicken goes out by use-by date, rice by arrival, in the same kitchen; the stock code locks, writes
  the ledger and updates batches without knowing which rule applies.
- **Interview angle:** "100 buyers, stock 10": a row lock and `available` read under it; deadlock-free multi-item holds
  (lock in item-id order, not recipe order); "cancel after cooking" consumes, not releases; a books invariant checked
  after every scenario (ledger replays to the row, batches add up to on_hand).

## Strategy (tenders) + Builder Director (invoices): counter payment (7c-2)
```
POST /pos/bills/{id}/payments {method, client_key, amount?}
  PosPayments.pay: replay? -> (WALLET: verify the customer's code, bound to bill + amount) -> bill FOR UPDATE
    -> shift FOR SHARE -> order FOR UPDATE -> due = total - captured - pending
    -> TENDERS[method].take(ctx, payment)      # CashTender / CardTender / UpiTender / WalletTender
    -> INSERT pos_payments -> settled? -> bill PAID, order CAPTURED (method or SPLIT)
       -> InvoiceDirector.counter_sale(...).check() -> advisory INVOICE_NUMBER -> max(seq)+1 -> build() -> INSERT
online order DELIVERED -> OrderStatusChanged -> `invoicing` consumer -> order FOR UPDATE -> InvoiceDirector.online_order
```
- **Why Strategy for tenders:** four ways to take money with different rules (change, a reference, an asynchronous
  gateway, a ledger debit after a code) behind ONE step; the invoker owns locking, the amount check, the row and the
  settlement, so a new tender (a voucher) is one class + a CHECK value.
- **Why a Builder with `check()` before the number:** the number must be the LAST thing taken (under a lock held as
  briefly as possible) and never wasted on an invoice that does not add up. The Director names the two payment
  recipes (counter tenders vs online wallet + method).
- **Interview angle:** gap-free numbering without a sequence; the financial year in the outlet's zone (1 April 00:00
  IST is 31 March in UTC); an OTP that approves an exact amount; no void once money is in.

## Command (+ LIFO undo) + Builder Director: the POS (7c-1)
```
cashier (open shift) -> POST /pos/bills -> OPEN bill
AddItem / ChangeQty / RemoveItem / ApplyDiscount / Hold / Resume / Void   # each a PosCommand
  PosService.run: bill FOR UPDATE -> command.execute(ctx) -> params {before, after} -> bill version +1
                  -> command_log row (+ audit row), ONE transaction
undo: newest command not undone (UUIDv7 order under the lock) -> command.undo(params) if its precondition still holds
send: price (the online engine, counter context, the discount as a one-off rule) -> OrderDirector.build_pos_order
      -> order CONFIRMED + OrderConfirmed -> 7a KOTs per station
```
- **Why Command for the POS:** a cashier's screen is a sequence of small, reversible actions. As objects they carry
  their own inverse and their own record (what changed, who), so "undo" is generic (LIFO over the log), audits are
  complete, and a manager can read the bill's story. The same shape as the kitchen's assign / revoke, a second
  invoker over the same `command_log`.
- **Why a Director:** an order is assembled differently per channel. `build_pos_order` names the counter recipe
  (outlet + pricing + counter, no saga / address), the online recipe stays in the checkout step: neither caller can
  mix the parts, and `build()` still refuses an incomplete one.
- **Interview angle:** "two terminals edit one bill" -> the bill row lock serialises them (20 concurrent adds, every
  one counted); "a stale screen" -> `expected_version`, bumped by EVERY command (a line-only change too: that was a
  bug the concurrency test found). "Undo after someone else's change" -> LIFO + each undo re-checks its precondition.

