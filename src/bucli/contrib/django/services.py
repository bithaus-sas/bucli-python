"""What the SaaS calls: subscribe, open the portal, change plan, cancel, sync.

Every function takes the SaaS's account (an instance of ``BUCLI_ACCOUNT_MODEL``)
and talks to Bucli OUTSIDE any database transaction; the local copy is written
only by ``store_subscription``, from an object Bucli just answered.

Nothing here activates a plan from ``success_url``: the activation comes from
the webhook (``views.BucliWebhookView``) or from ``sync``.
"""

from __future__ import annotations

import datetime
import logging
import re
from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from bucli.client import Bucli
from bucli.constants import ENDED_STATUSES, RUNNING_STATUSES
from bucli.contrib.django import conf
from bucli.contrib.django.exceptions import AlreadySubscribed, BillingStateError, NotSubscribed, UnknownPrice
from bucli.contrib.django.models import BillingAccount
from bucli.contrib.django.signals import subscription_changed
from bucli.errors import InvalidRequestError
from bucli.objects import BucliObject

logger = logging.getLogger("bucli.contrib.django")

#: The fields of the local copy whose change fires ``subscription_changed``.
TRACKED_FIELDS = (
    "bucli_subscription_id",
    "bucli_customer_id",
    "status",
    "price_id",
    "plan",
    "pending_price_id",
    "current_period_end",
    "trial_end",
    "cancel_at_period_end",
    "items",
    "livemode",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def ref(value: Any) -> str:
    """The id of a related field, expanded (``{"id": ...}``) or not."""
    if isinstance(value, dict):
        return value.get("id") or ""
    return value or ""


def parse_datetime(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    if isinstance(value, datetime.datetime):
        return value
    if isinstance(value, int | float):
        return datetime.datetime.fromtimestamp(value, tz=datetime.UTC)
    parsed = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed


#: The metadata key that names the SaaS account on Bucli's objects
#: (``"tenants.tenant:42"``): the customers and checkouts ``start_checkout``
#: creates carry it, and an import file should put it on each subscription.
ACCOUNT_METADATA_KEY = "bucli_account"


#: The metadata key of a PRICE that names the plan it gives, one of ``BUCLI_PLANS``.
PLAN_METADATA_KEY = "bucli_plan"
#: The metadata key of a PRICE out of the map that an account may buy with these
#: services: ``"true"``. Giving a plan is not being on sale: without it, they
#: never sell a price agreed with one customer to another who sends its id.
CHECKOUT_METADATA_KEY = "bucli_checkout"


def account_label(account) -> str:
    """``"<BUCLI_ACCOUNT_MODEL in lowercase>:<pk>"``: the same for a proxy instance."""
    return f"{conf.account_model_label().lower()}:{account.pk}"


def _labeled_pk(label: str) -> Any:
    """The pk a ``bucli_account`` label names (as the model's pk), or ``None``.
    The model part ignores case, and the pk is read as the model reads it
    (``"042"`` is ``42``; a UUID in capitals is the same UUID)."""
    model_label, sep, pk = (label or "").rpartition(":")
    if not sep or not pk or model_label.lower() != conf.account_model_label().lower():
        return None
    model = apps.get_model(conf.account_model_label())
    try:
        return model._meta.pk.to_python(pk)
    except (ValueError, TypeError, ValidationError):
        return None


def account_from_label(label: str):
    """The SaaS account a ``bucli_account`` label names, or ``None``."""
    pk = _labeled_pk(label)
    if pk is None:
        return None
    model = apps.get_model(conf.account_model_label())
    try:
        return model._default_manager.filter(pk=pk).first()
    except (ValueError, TypeError, ValidationError):
        return None


def names_account(label: str, billing: BillingAccount) -> bool:
    """``label`` names the billing's account."""
    pk = _labeled_pk(label)
    return pk is not None and pk == apps.get_model(conf.account_model_label())._meta.pk.to_python(billing.account_id)


def label_of(subscription: dict) -> str:
    """The ``metadata.bucli_account`` a subscription carries, or ``""``."""
    metadata = subscription.get("metadata")
    return str(metadata.get(ACCOUNT_METADATA_KEY) or "") if isinstance(metadata, dict) else ""


def _client(client: Bucli | None) -> Bucli:
    return client or conf.get_client()


def get_billing_account(account) -> BillingAccount:
    """The ``BillingAccount`` of ``account`` (or itself), created when missing."""
    if isinstance(account, BillingAccount):
        return account
    try:
        # The instance cached on ``account.bucli_billing``, re-read: what the
        # services store on it is what ``access.has_access(account)`` reads next.
        billing = account.bucli_billing
        billing.refresh_from_db()
    except BillingAccount.DoesNotExist:
        billing, _ = BillingAccount.objects.get_or_create(account=account)
        account.bucli_billing = billing
    return billing


def subscription_items(subscription: dict) -> list[dict]:
    items = subscription.get("items") or {}
    return list(items.get("data") or []) if isinstance(items, dict) else []


def _metadata(price: Any, key: str) -> str:
    metadata = price.get("metadata") if isinstance(price, dict) else None
    return str(metadata.get(key) or "").strip() if isinstance(metadata, dict) else ""


def plan_of(price: Any, plans: dict[str, str] | None = None) -> str:
    """The plan ``price`` gives, or ``""``: the one ``BUCLI_PRICE_PLANS`` says, else
    its ``metadata.bucli_plan`` when it is one of ``BUCLI_PLANS`` (only from the
    whole object: an id has no metadata)."""
    plans = conf.price_plans() if plans is None else plans
    price_id = ref(price)
    if price_id in plans:
        return plans[price_id]
    named = _metadata(price, PLAN_METADATA_KEY)
    return named if named and named in conf.plans() else ""


def base_item(subscription: dict, plans: dict[str, str] | None = None) -> tuple[dict | None, str]:
    """``(item, price_id)`` of the item that sets the plan: the first whose price is
    in ``BUCLI_PRICE_PLANS``, else the first whose price names its plan
    (``plan_of``), else the subscription's ``price`` (its first item).

    With ``BUCLI_PLANS``, a price mapped to ``""`` (a seat) comes after every
    price that gives a plan: it never takes the plan away."""
    plans = conf.price_plans() if plans is None else plans
    items = subscription_items(subscription)
    if conf.plans():
        for item in items:
            if plans.get(ref(item.get("price"))):
                return item, ref(item.get("price"))
        for item in items:
            if plan_of(item.get("price"), plans):
                return item, ref(item.get("price"))
    for item in items:
        price_id = ref(item.get("price"))
        if price_id in plans:
            return item, price_id
    first = items[0] if items else None
    return first, ref(subscription.get("price")) or (ref(first.get("price")) if first else "")


def _snapshot(billing: BillingAccount) -> dict[str, Any]:
    return {field: getattr(billing, field) for field in TRACKED_FIELDS}


def _should_track(billing: BillingAccount, subscription: dict, tracked: dict | None = None) -> bool:
    """A subscription other than the tracked one replaces it only when it runs,
    or when the tracked one is over (an old canceled subscription never
    overwrites the active one).

    One that does not carry this account's ``metadata.bucli_account`` replaces
    only one that is over: a payment link or a ``pk_`` checkout made with the
    account's e-mail lands on its Bucli customer, and must not take the place
    of a plan running, paused or waiting for its first payment.

    ``tracked``: the tracked subscription as Bucli has it now (``sync``), whose
    status is believed over the local copy's (``status=""``: it no longer exists)."""
    current = billing.bucli_subscription_id
    if not current or current == subscription.get("id"):
        return True
    status = tracked.get("status") if tracked and tracked.get("id") == current else billing.status
    if status and status not in ENDED_STATUSES and not names_account(label_of(subscription), billing):
        return False
    if subscription.get("status") in RUNNING_STATUSES:
        return True
    return status in ENDED_STATUSES or not status


def _apply(billing: BillingAccount, subscription: dict) -> None:
    plans = conf.price_plans()
    item, price_id = base_item(subscription, plans)
    price = (item or {}).get("price")
    if ref(price) != price_id:
        price = subscription.get("price")
    billing.bucli_subscription_id = subscription.get("id") or ""
    billing.bucli_customer_id = ref(subscription.get("customer")) or billing.bucli_customer_id
    billing.status = subscription.get("status") or ""
    billing.price_id = price_id
    billing.plan = plan_of(price, plans)
    if price_id and price_id not in plans and not billing.plan:
        # An error, except once the subscription is over.
        logger.log(
            logging.WARNING if billing.status in ENDED_STATUSES else logging.ERROR,
            "Bucli: price %s of subscription %s (BillingAccount %s) gives no plan: add it to BUCLI_PRICE_PLANS, "
            "or set its metadata.%s to one of BUCLI_PLANS, and run bucli_sync",
            price_id,
            billing.bucli_subscription_id,
            billing.pk,
            PLAN_METADATA_KEY,
        )
    billing.pending_price_id = ref(subscription.get("pending_price"))
    billing.current_period_end = parse_datetime(subscription.get("current_period_end"))
    billing.trial_end = parse_datetime(subscription.get("trial_end"))
    billing.cancel_at_period_end = bool(subscription.get("cancel_at_period_end"))
    billing.livemode = bool(subscription.get("livemode"))
    billing.bucli_updated_at = parse_datetime(subscription.get("updated"))
    billing.items = [
        {
            "id": item.get("id"),
            "price": ref(item.get("price")),
            "quantity": item.get("quantity"),
            "plan": plans[ref(item.get("price"))]
            if ref(item.get("price")) in plans
            else plan_of(item.get("price"), plans) or None,
        }
        for item in subscription_items(subscription)
    ]


# ---------------------------------------------------------------------------
# The one writer of the local copy
# ---------------------------------------------------------------------------

#: ``store_subscription`` outcomes.
APPLIED = "applied"
UNCHANGED = "unchanged"
STALE = "stale"
NOT_TRACKED = "not_tracked"


def _freshness(billing: BillingAccount, subscription: dict) -> int | None:
    """How ``subscription`` compares with the local copy of the SAME
    subscription by Bucli's ``updated``: ``1`` newer, ``0`` same moment,
    ``-1`` older; ``None`` when it cannot be told (another subscription, or a
    side without ``updated``)."""
    if not billing.bucli_subscription_id or billing.bucli_subscription_id != subscription.get("id"):
        return None
    try:
        incoming = parse_datetime(subscription.get("updated"))
    except (TypeError, ValueError):
        return None
    stored = billing.bucli_updated_at
    if incoming is None or stored is None:
        return None
    return (incoming > stored) - (incoming < stored)


def store_subscription(
    billing: BillingAccount, subscription: dict, *, sequence: int | None = None, tracked: dict | None = None
) -> str:
    """Write ``subscription`` (fresh from Bucli) on the local copy, under the row's lock.

    Bucli's ``updated`` orders the copies of one subscription: one OLDER than
    the local copy is ``STALE`` — never overwrites it, from an event or from
    a sync —, a newer one always applies. When ``updated`` cannot tell (the
    same second, another subscription, an answer without it), ``sequence``
    does: an event older than the last applied one is ``STALE`` (the stored
    copy was fetched after a later event, so it already includes this
    change). A sync passes no sequence. Fires ``subscription_changed`` after
    the commit when something changed."""
    now = timezone.now()
    with transaction.atomic():
        locked = BillingAccount.objects.select_for_update().get(pk=billing.pk)
        freshness = _freshness(locked, subscription)
        if freshness == -1:
            return STALE
        if freshness != 1 and sequence is not None and sequence < locked.last_event_sequence:
            return STALE
        if not _should_track(locked, subscription, tracked):
            return NOT_TRACKED
        before = _snapshot(locked)
        _apply(locked, subscription)
        if sequence is not None:
            locked.last_event_sequence = max(sequence, locked.last_event_sequence)
            locked.last_event_at = now
        locked.last_synced_at = now
        locked.save()
        after = _snapshot(locked)
        for field in (
            *TRACKED_FIELDS,
            "bucli_updated_at",
            "last_event_sequence",
            "last_event_at",
            "last_synced_at",
            "updated_at",
        ):
            setattr(billing, field, getattr(locked, field))
        if before == after:
            return UNCHANGED

        def notify() -> None:
            results = subscription_changed.send_robust(
                sender=BillingAccount,
                account=locked.account,
                billing_account=locked,
                previous_status=before["status"],
                status=after["status"],
                previous_plan=before["plan"],
                plan=after["plan"],
            )
            for receiver, result in results:
                if isinstance(result, Exception):
                    logger.error("Bucli: subscription_changed receiver %r failed: %s", receiver, result)

        transaction.on_commit(notify)
        return APPLIED


# ---------------------------------------------------------------------------
# What the SaaS calls
# ---------------------------------------------------------------------------


#: What may be asked for: an id from a request goes in the URL.
PRICE_ID = re.compile(r"price_[A-Za-z0-9]{1,58}")
#: Bucli's default limit of items in a subscription: with ``BUCLI_PLANS``, a
#: longer list is refused before asking for each price.
MAX_ITEMS = 20


def _read_price(api: Bucli, price_id: str) -> dict | None:
    """The price as Bucli has it now, or ``None``: only that same price is believed."""
    try:
        price = api.prices.retrieve(price_id)
    except InvalidRequestError as error:
        if error.code != "resource_missing":
            raise
        return None
    return price if price.get("object") == "price" and price.get("id") == price_id else None


def _is_private(price: dict) -> bool:
    """``private`` in Bucli: sold only to a customer the merchant names. These
    services never know whether a price id came from the browser, so they never
    sell one — the merchant does, from Bucli."""
    return price.get("private") is True


def _on_sale(price: dict) -> bool:
    named = _metadata(price, PLAN_METADATA_KEY)
    return (
        price.get("active") is True
        and price.get("type") == "recurring"
        and _metadata(price, CHECKOUT_METADATA_KEY).lower() == "true"
        # A plan not allowed (yet) is not an add-on: it would give its plan
        # to whoever bought it the day the setting has it.
        and (not named or named in conf.plans())
    )


def _check_prices(price_ids: list[str], client: Bucli | None) -> dict[str, dict]:
    """Refuse (``UnknownPrice``) what the account may not buy by itself. Returns
    the prices read from Bucli.

    Every price is read: none may be ``private`` (map included). Without
    ``BUCLI_PLANS``, one price of ``BUCLI_PRICE_PLANS`` is enough. With it, at
    least one must give a plan and EVERY price out of the map — seats and
    add-ons too, also beside one of the map — must be on sale in Bucli: whatever
    is bought today may give a plan tomorrow (its label or the map changes, the
    item that set the plan goes)."""
    plans = conf.price_plans()
    with_plans = bool(conf.plans())
    if not with_plans and not any(price_id in plans for price_id in price_ids):
        raise UnknownPrice(
            f"Ningún precio da un plan: revisa BUCLI_PRICE_PLANS, o BUCLI_PLANS y metadata.{PLAN_METADATA_KEY}."
        )
    if len(price_ids) > MAX_ITEMS:
        raise UnknownPrice(f"Una suscripción admite hasta {MAX_ITEMS} ítems.")
    asked = list(dict.fromkeys(price_ids))
    if not all(isinstance(price_id, str) and PRICE_ID.fullmatch(price_id) for price_id in asked):
        raise UnknownPrice("Cada precio debe ser el id de un precio de Bucli (price_…).")
    found = not with_plans or any(plans.get(price_id) for price_id in price_ids)
    read: dict[str, dict] = {}
    for price_id in asked:
        price = _read_price(_client(client), price_id)
        if price is None or _is_private(price) or (with_plans and price_id not in plans and not _on_sale(price)):
            raise UnknownPrice(f"El precio {price_id} no está a la venta.")
        read[price_id] = price
        found = found or bool(plan_of(price, plans))
    if not found:
        raise UnknownPrice(
            f"Ningún precio da un plan: revisa BUCLI_PRICE_PLANS, o BUCLI_PLANS y metadata.{PLAN_METADATA_KEY}."
        )
    return read


def _plan_item(items: list[dict], subscription: dict, price_id: str, read: dict[str, dict]) -> tuple[dict, str]:
    """``(item, its price)`` that a change to ``price_id`` replaces. Refused when
    another item would then set the plan (the account would get a plan other
    than the one it asked for) and, with ``BUCLI_PLANS``, when no item gives one
    now: the first may be the seats, and the change would charge one plan per seat."""
    item, current = base_item(subscription)
    if item is None or not item.get("id"):
        raise NotSubscribed("No se encontró el ítem del plan en la suscripción.")
    if conf.plans() and not plan_of(item.get("price")):
        raise BillingStateError(
            f"Ningún ítem de la suscripción da un plan: corrige metadata.{PLAN_METADATA_KEY} de su precio o "
            "BUCLI_PRICE_PLANS."
        )
    target = read.get(price_id, price_id)
    after = [{**row, "price": target} if row.get("id") == item["id"] else row for row in items]
    then, _price_id = base_item({**subscription, "price": None, "items": {"data": after}})
    if then is None or then.get("id") != item["id"]:
        raise BillingStateError("Otro ítem de la suscripción fijaría el plan: cámbialo desde Bucli.")
    return item, current


#: Bucli's limit for a customer's ``external_id``.
EXTERNAL_ID_MAX_LENGTH = 120


def _find_customer(api: Bucli, *, external_id: str | None, email: str) -> str:
    """The id of the customer with that ``external_id`` or, without one, that
    e-mail — or ``""``."""
    found = (
        api.customers.list(external_id=external_id, limit=1)
        if external_id
        else api.customers.list(email=email, limit=1)
    )
    return found.data[0]["id"] if found.data else ""


def ensure_customer(
    account,
    email: str,
    *,
    name: str | None = None,
    external_id: str | None = None,
    phone: str | None = None,
    fiscal: dict[str, Any] | None = None,
    client: Bucli | None = None,
) -> BillingAccount:
    """The account's Bucli customer: the linked one, the one found by
    ``external_id`` (one customer per account, two companies of one owner never
    mixed) or a new one. Saves the link.

    Without ``external_id``, the account's label (``bucli_account``) is: a
    customer without one is found by its e-mail, and a payment link or a ``pk_``
    checkout with that e-mail would land on it. Only a label longer than Bucli
    allows falls back to the e-mail.

    ``fiscal`` is the customer's data for the electronic invoice (see
    ``DATOS-DEL-CLIENTE.md``): sent when the customer is created; an existing
    customer gets it with ``sync_customer``."""
    billing = get_billing_account(account)
    if billing.bucli_customer_id:
        return billing
    if external_id is not None and str(external_id) != "":
        external_id = str(external_id)
    else:
        label = account_label(billing.account)
        external_id = label if len(label) <= EXTERNAL_ID_MAX_LENGTH else None
    api = _client(client)
    customer_id = _find_customer(api, external_id=external_id, email=email)
    if not customer_id:
        metadata = {ACCOUNT_METADATA_KEY: account_label(billing.account)}
        try:
            customer_id = api.customers.create(
                email=email, name=name, external_id=external_id, phone=phone, fiscal=fiscal, metadata=metadata
            )["id"]
        except InvalidRequestError as error:
            if error.code != "resource_already_exists":
                raise
            customer_id = _find_customer(api, external_id=external_id, email=email)
            if not customer_id:
                raise
    BillingAccount.objects.filter(pk=billing.pk).update(bucli_customer_id=customer_id, updated_at=timezone.now())
    billing.bucli_customer_id = customer_id
    return billing


#: What ``sync_customer`` may change on the Bucli customer.
CUSTOMER_FIELDS = ("email", "name", "phone", "fiscal")


def sync_customer(account, *, client: Bucli | None = None, **fields: Any) -> BucliObject | None:
    """Send the account's current data to its Bucli customer: ``email``,
    ``name``, ``phone`` and ``fiscal`` (whole: it replaces the previous one).
    ``None`` = not sent (an account whose fiscal data are still incomplete
    sends no ``fiscal``). Call it after the account's billing data change
    (from a task, after the commit). Without a linked customer it does
    nothing (``ensure_customer`` sends the data when the customer is
    created)."""
    unknown = sorted(set(fields) - set(CUSTOMER_FIELDS))
    if unknown:
        raise ValueError(f"sync_customer no envía «{unknown[0]}»: solo {', '.join(CUSTOMER_FIELDS)}.")
    billing = get_billing_account(account)
    if not billing.bucli_customer_id or not fields:
        return None
    params = {key: value for key, value in fields.items() if value is not None}
    if not params:
        return None
    return _client(client).customers.update(billing.bucli_customer_id, **params)


def _line_items(items: Any) -> list[dict[str, Any]]:
    """``items`` as Bucli's ``line_items``: ``"price_…"``, ``("price_…", 3)`` or
    ``{"price": "price_…", "quantity": 3}`` each (quantity 1 by default)."""
    lines = []
    for item in items:
        if isinstance(item, str):
            price, quantity = item, None
        elif isinstance(item, dict):
            price, quantity = item.get("price"), item.get("quantity")
        else:
            price, quantity = item
        if not price:
            raise ValueError("Cada ítem necesita su price (price_…).")
        lines.append({"price": price, **({"quantity": quantity} if quantity is not None else {})})
    if not lines:
        raise ValueError("Envía al menos un ítem.")
    return lines


def start_checkout(
    account,
    price_id: str | None = None,
    success_url: str | None = None,
    cancel_url: str | None = None,
    email: str | None = None,
    *,
    items: list[Any] | None = None,
    quantity: int | None = None,
    name: str | None = None,
    external_id: str | None = None,
    phone: str | None = None,
    fiscal: dict[str, Any] | None = None,
    customer_fields: list[str] | None = None,
    trial_days: int | None = None,
    metadata: dict[str, str] | None = None,
    subscription_metadata: dict[str, str] | None = None,
    client: Bucli | None = None,
) -> BucliObject:
    """The «Suscribirme» button: creates (or reuses) the Bucli customer and a
    checkout session; redirect the user to ``session.url``.

    One plan (``price_id``, + ``quantity``) or several items
    (``items=[("price_pro", 1), {"price": "price_seat", "quantity": 3}]``: the plan,
    extra seats, add-ons). ``_check_prices`` says what may be bought.
    The subscription it creates carries ``metadata.bucli_account`` (plus
    ``subscription_metadata``), so a webhook or ``discover`` finds the account.

    The account is NOT activated here, nor at ``success_url``: the webhook does
    it when Bucli says the subscription runs."""
    if not success_url or not email:
        raise ValueError("start_checkout necesita success_url y email.")
    if (price_id is None) == (items is None):
        raise ValueError("Envía price_id o items, uno de los dos.")
    if get_billing_account(account).is_running:
        raise AlreadySubscribed("La cuenta ya tiene una suscripción en curso: cambia el plan o abre el portal.")
    if items is not None:
        if quantity is not None:
            raise ValueError("Con items, cada ítem lleva su quantity.")
        lines = _line_items(items)
        _check_prices([line["price"] for line in lines], client)
    else:
        _check_prices([price_id], client)
        lines = None
    linked = bool(get_billing_account(account).bucli_customer_id)
    billing = ensure_customer(
        account, email, name=name, external_id=external_id, phone=phone, fiscal=fiscal, client=client
    )
    if linked:
        # An account linked earlier: its customer gets what it brings now.
        sync_customer(account, phone=phone, fiscal=fiscal, client=client)
    label = {ACCOUNT_METADATA_KEY: account_label(billing.account)}
    return _client(client).checkout_sessions.create(
        price=price_id,
        quantity=quantity,
        line_items=lines,
        success_url=success_url,
        cancel_url=cancel_url,
        customer=billing.bucli_customer_id,
        customer_fields=customer_fields,
        trial_days=trial_days,
        client_reference_id=str(billing.account.pk),
        metadata={**label, **(metadata or {})},
        subscription_data={"metadata": {**(subscription_metadata or {}), **label}},
    )


def portal_url(account, return_url: str | None = None, *, client: Bucli | None = None) -> str:
    """The customer portal (card, invoices, data, cancel); valid one hour — create it per click."""
    billing = get_billing_account(account)
    if not billing.bucli_customer_id:
        raise NotSubscribed("La cuenta todavía no tiene cliente en Bucli.")
    return _client(client).portal_sessions.create(customer=billing.bucli_customer_id, return_url=return_url)["url"]


def _running_subscription(billing: BillingAccount) -> str:
    if not billing.bucli_subscription_id or billing.is_ended:
        raise NotSubscribed("La cuenta no tiene una suscripción en curso.")
    return billing.bucli_subscription_id


PRORATE = "create_prorations"
NO_PRORATION = "none"


def preview_plan_change(account, price_id: str, *, client: Bucli | None = None) -> BucliObject:
    """What changing the plan to ``price_id`` costs NOW (a ``subscription_quote``):
    show its ``amount`` and lines, then call ``change_plan(...,
    proration_behavior="create_prorations", expected_amount=quote["amount"])``.
    Nothing changes."""
    read = _check_prices([price_id], client)
    billing = get_billing_account(account)
    api = _client(client)
    subscription = api.subscriptions.retrieve(_running_subscription(billing))
    items = subscription_items(subscription)
    if len(items) <= 1:
        return api.subscriptions.preview(subscription["id"], price=price_id)
    item, _current = _plan_item(items, subscription, price_id, read)
    target = [
        {"id": row["id"], "price": price_id if row.get("id") == item["id"] else ref(row.get("price"))}
        | ({"quantity": row["quantity"]} if row.get("quantity") is not None else {})
        for row in items
    ]
    return api.subscriptions.preview(subscription["id"], items=target)


def change_plan(
    account,
    price_id: str,
    *,
    proration_behavior: str = NO_PRORATION,
    expected_amount: int | None = None,
    client: Bucli | None = None,
) -> BillingAccount:
    """Change the plan (``base_item``) to a price that gives one and may be bought
    (``_check_prices``).

    ``proration_behavior="none"`` (the default): it applies now and is billed
    from the next period. ``"create_prorations"`` with ``expected_amount`` (the
    ``amount`` of ``preview_plan_change``): an upgrade is charged now, prorated,
    and applies when Wompi approves it (the webhook updates the account; a
    failure arrives as ``subscription.update_failed``); a downgrade waits for the
    renewal. A stale amount raises ``bucli.InvalidRequestError`` with
    ``code == "quote_changed"`` and the new quote in ``error.quote``."""
    if proration_behavior not in (NO_PRORATION, PRORATE):
        raise ValueError('proration_behavior es "none" o "create_prorations".')
    if proration_behavior == PRORATE and expected_amount is None:
        raise ValueError("Con create_prorations envía expected_amount: el amount de preview_plan_change.")
    read = _check_prices([price_id], client)
    change = {"proration_behavior": proration_behavior}
    if proration_behavior == PRORATE:
        change["expected_amount"] = expected_amount
    billing = get_billing_account(account)
    api = _client(client)
    subscription = api.subscriptions.retrieve(_running_subscription(billing))
    items = subscription_items(subscription)
    if len(items) <= 1:
        updated = api.subscriptions.update(subscription["id"], price=price_id, **change)
        # Only a subscription is ever stored: an answer of another kind (a pending
        # change) is followed by the subscription as it is now.
        is_subscription = isinstance(updated, dict) and updated.get("object") == "subscription"
        subscription = updated if is_subscription else api.subscriptions.retrieve(subscription["id"])
    else:
        item, current = _plan_item(items, subscription, price_id, read)
        if current != price_id:
            api.subscription_items.update(item["id"], price=price_id, **change)
        subscription = api.subscriptions.retrieve(subscription["id"])
    store_subscription(billing, subscription)
    return billing


def cancel(
    account,
    at_period_end: bool = True,
    *,
    reason: str | None = None,
    comment: str | None = None,
    client: Bucli | None = None,
) -> BillingAccount:
    """Cancel at the end of the period (default) or now."""
    billing = get_billing_account(account)
    subscription = _client(client).subscriptions.cancel(
        _running_subscription(billing), at_period_end=at_period_end, reason=reason, comment=comment
    )
    store_subscription(billing, subscription)
    return billing


def reactivate(account, *, client: Bucli | None = None) -> BillingAccount:
    """Undo a cancellation scheduled for the end of the period."""
    billing = get_billing_account(account)
    subscription = _client(client).subscriptions.update(_running_subscription(billing), cancel_at_period_end=False)
    store_subscription(billing, subscription)
    return billing


def _pick(candidates: list[dict], billing: BillingAccount) -> dict | None:
    """The subscription the account should follow: a running one labeled for the
    account, else the tracked one if running or not over (paused, waiting for
    its first payment), else another running one, else the tracked one, else
    one labeled for it, else the newest. One labeled for another account is
    never picked; a sync after a crossed purchase gives the account back its
    own subscription."""
    tracked = billing.bucli_subscription_id

    def mine(sub: dict) -> bool:
        return names_account(label_of(sub), billing)

    def followed(sub: dict) -> bool:
        return sub.get("id") == tracked

    candidates = [sub for sub in candidates if not label_of(sub) or mine(sub) or followed(sub)]
    running = [sub for sub in candidates if sub.get("status") in RUNNING_STATUSES]
    for sub in running:
        if mine(sub):
            return sub
    for sub in candidates:
        if followed(sub) and sub.get("status") not in ENDED_STATUSES:
            return sub
    if running:
        return running[0]
    for test in (followed, mine):
        for sub in candidates:
            if test(sub):
                return sub
    return candidates[0] if candidates else None


def sync(account, *, client: Bucli | None = None) -> BillingAccount:
    """Read the account's subscription(s) again from Bucli and store the right one.

    For missed webhooks, a migration or a support case (``manage.py bucli_sync``)."""
    billing = get_billing_account(account)
    api = _client(client)
    candidates: list[dict] = []
    if billing.bucli_customer_id:
        candidates = list(api.subscriptions.list(customer=billing.bucli_customer_id, limit=20).auto_paging_iter())
    if billing.bucli_subscription_id and not any(c.get("id") == billing.bucli_subscription_id for c in candidates):
        try:
            candidates.append(api.subscriptions.retrieve(billing.bucli_subscription_id))
        except InvalidRequestError as error:
            if error.code != "resource_missing":
                raise
    chosen = _pick(candidates, billing)
    if chosen is None:
        BillingAccount.objects.filter(pk=billing.pk).update(last_synced_at=timezone.now())
        return billing
    tracked = next((c for c in candidates if c.get("id") == billing.bucli_subscription_id), None)
    if tracked is None and billing.bucli_subscription_id:
        tracked = {"id": billing.bucli_subscription_id, "status": ""}  # gone from Bucli
    store_subscription(billing, chosen, tracked=tracked)
    return billing


def link(account, *, customer_id: str, subscription_id: str = "", client: Bucli | None = None) -> BillingAccount:
    """Tie an account to an existing Bucli customer (and subscription), then sync.

    For customers migrated with ``import_subscriptions`` whose subscriptions do
    not carry ``metadata.bucli_account``: use the ids of the import report.

    Another subscription forgets the ``updated`` stored for the old one: kept,
    it made the sync compare the new one against it and skip it as ``stale``
    when it was older, leaving the new id with the old one's status and plan."""
    billing = get_billing_account(account)
    fields = {"bucli_customer_id": customer_id, "updated_at": timezone.now()}
    if subscription_id and subscription_id != billing.bucli_subscription_id:
        fields["bucli_subscription_id"] = subscription_id
        fields["bucli_updated_at"] = None
    BillingAccount.objects.filter(pk=billing.pk).update(**fields)
    billing.refresh_from_db()
    return sync(billing, client=client)


def discover(*, client: Bucli | None = None) -> dict[str, int]:
    """Walk every Bucli subscription and store those whose ``metadata.bucli_account``
    names an account of the SaaS (``manage.py bucli_sync --discover``): how the
    migrated customers get their ``BillingAccount`` without a webhook."""
    counts = {"seen": 0, "linked": 0, "skipped": 0}
    for subscription in _client(client).subscriptions.list(limit=100).auto_paging_iter():
        counts["seen"] += 1
        metadata = subscription.get("metadata") or {}
        account = account_from_label(metadata.get(ACCOUNT_METADATA_KEY, ""))
        if account is None:
            counts["skipped"] += 1
            continue
        billing = get_billing_account(account)
        outcome = store_subscription(billing, subscription)
        counts["linked" if outcome in (APPLIED, UNCHANGED) else "skipped"] += 1
    return counts
