"""What the Bucli API promises and this library relies on.

Mirrors Bucli's API constants; ``tests/test_contract.py`` fails when they
drift apart.
"""

#: The date-version this library is written against (``Bucli-Version``).
API_VERSION = "2026-11-01"

DEFAULT_BASE_URL = "https://api.bucli.co"
API_PREFIX = "/v1"

#: Headers of the API.
VERSION_HEADER = "Bucli-Version"
IDEMPOTENCY_HEADER = "Idempotency-Key"
REPLAYED_HEADER = "Idempotent-Replayed"
REQUEST_ID_HEADER = "Request-Id"
SIGNATURE_HEADER = "Bucli-Signature"
SIGNATURE_SCHEME = "v1"
SIGNATURE_TOLERANCE_SECONDS = 300

#: Key prefixes. The key decides the mode; a publishable key (``pk_``) lives
#: in a browser and has no business in a server library.
SECRET_KEY_PREFIXES = ("sk_test_", "sk_live_")
PUBLISHABLE_KEY_PREFIXES = ("pk_test_", "pk_live_")

#: Subscription statuses (the subscription statuses of Bucli's API).
INCOMPLETE = "incomplete"
INCOMPLETE_EXPIRED = "incomplete_expired"
TRIALING = "trialing"
ACTIVE = "active"
PAST_DUE = "past_due"
CANCELED = "canceled"
PAUSED = "paused"
SUBSCRIPTION_STATUSES = (INCOMPLETE, INCOMPLETE_EXPIRED, TRIALING, ACTIVE, PAST_DUE, CANCELED, PAUSED)
#: A subscription that is still billing (Bucli's ``RUNNING``).
RUNNING_STATUSES = (TRIALING, ACTIVE, PAST_DUE)
#: A subscription that will never bill again.
ENDED_STATUSES = (CANCELED, INCOMPLETE_EXPIRED)

#: A payment method's ``type``: a card, or a Nequi account the customer
#: approved in their app for automatic charges.
PAYMENT_METHOD_CARD = "card"
PAYMENT_METHOD_NEQUI = "nequi"
#: A Bancolombia account the customer authorized on the bank's site («Botón Bancolombia»).
PAYMENT_METHOD_BANCOLOMBIA = "bancolombia_transfer"
PAYMENT_METHOD_TYPES = (PAYMENT_METHOD_CARD, PAYMENT_METHOD_NEQUI, PAYMENT_METHOD_BANCOLOMBIA)
#: A payment method's ``status``. Nequi (and a Bancolombia account) is born ``pending``
#: while the customer approves it (in the app, on the bank's site), then ``available`` or ``failed``
#: (``failure_code``: declined · expired · replaced · source_refused).
PAYMENT_METHOD_PENDING = "pending"
PAYMENT_METHOD_AVAILABLE = "available"
PAYMENT_METHOD_FAILED = "failed"
PAYMENT_METHOD_DETACHED = "detached"
PAYMENT_METHOD_SUSPENDED = "suspended"
PAYMENT_METHOD_STATUSES = (
    PAYMENT_METHOD_PENDING,
    PAYMENT_METHOD_AVAILABLE,
    PAYMENT_METHOD_FAILED,
    PAYMENT_METHOD_DETACHED,
    PAYMENT_METHOD_SUSPENDED,
)

#: How a subscription's invoices are collected (``collection_method``): charged to the
#: saved payment method, or emailed with a link to pay them on Bucli's page.
CHARGE_AUTOMATICALLY = "charge_automatically"
SEND_INVOICE = "send_invoice"
COLLECTION_METHODS = (CHARGE_AUTOMATICALLY, SEND_INVOICE)
#: A payment's ``source``: a charge of a saved method, paid by the customer on the
#: invoice's page (``payment_method_type``: pse · nequi · bancolombia_transfer), or by hand.
PAYMENT_SOURCE_WOMPI = "wompi"
PAYMENT_SOURCE_PAGE = "page"
PAYMENT_SOURCE_MANUAL = "manual"

#: Every event type Bucli sends (the event types of Bucli's API).
EVENT_TYPES = (
    "customer.created",
    "customer.updated",
    "customer.deleted",
    "product.created",
    "product.updated",
    "subscription.created",
    "subscription.updated",
    "subscription.canceled",
    "subscription.past_due",
    "subscription.update_failed",
    "subscription.trial_will_end",
    "invoice.created",
    "invoice.paid",
    "invoice.payment_failed",
    "invoice.voided",
    "invoice.updated",
    "invoice.sent",
    "invoice.overdue",
    "notice.sent",
    "charge.refunded",
    "invoice.fiscal_document.issued",
    "invoice.fiscal_document.rejected",
    "payment_method.attached",
    "payment_method.detached",
    "payment_method.suspended",
    "payment_method.expiring",
    "checkout.session.completed",
    "checkout.session.expired",
    "entitlements.updated",
    "meter.threshold_reached",
    "meter.exhausted",
    "grant.created",
    "grant.expired",
    "grant.withdrawn",
)

#: A product's ``storefront.placement``: a card among the main plans, or a
#: line under them (sold, but not as a card).
PLACEMENT_MAIN = "main"
PLACEMENT_SECONDARY = "secondary"
#: A product's ``kind``, read by Bucli from its rules and prices.
PRODUCT_KIND_PLAN = "plan"
PRODUCT_KIND_ADDON = "addon"
PRODUCT_KIND_ONE_TIME = "one_time"
PRODUCT_KIND_TRIAL = "trial"

#: A customer's access in its entitlements.
ACCESS_FULL = "full"
ACCESS_READ_ONLY = "read_only"
ACCESS_NONE = "none"
#: ``-1`` in a limit or a balance: unlimited.
UNLIMITED = -1
