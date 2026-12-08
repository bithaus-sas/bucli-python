"""The plan a price names by itself (``metadata.bucli_plan``, one of
``BUCLI_PLANS``), and what an account may buy with it: giving a plan is not
being on sale (``metadata.bucli_checkout``)."""

import json

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from bucli import BucliError
from bucli.contrib.django import access, conf, services
from bucli.contrib.django.exceptions import BillingStateError, UnknownPrice
from bucli.contrib.django.models import BillingAccount

from factories import API, checkout_session, error, event, item, page, price, subscription
from helpers import BucliTestCase

PLANS = ["basic", "pro", "business"]
LOGGER = "bucli.contrib.django"


def labelled(price_id, plan="business", **metadata):
    return dict(price(price_id), metadata={"bucli_plan": plan, **metadata})


def on_sale(price_id, plan="business", **fields):
    return dict(labelled(price_id, plan, bucli_checkout="true"), **fields)


def line(item_id, price_object):
    return dict(item(item_id, price_object["id"]), price=price_object)


class PlansSettingTests(SimpleTestCase):
    def test_a_list_of_names(self):
        assert conf.plans() == frozenset()
        with override_settings(BUCLI_PLANS=("basic", "pro")):
            assert conf.plans() == {"basic", "pro"}

    def test_anything_else_is_refused(self):
        # A string too: «pro» in «enterprise-pro» is True.
        for value in ("business", {"business": 1}, ["pro", ""], ["pro "], ["pro", 3], ["p" * 65]):
            with (
                self.subTest(value=value),
                override_settings(BUCLI_PLANS=value),
                pytest.raises(ImproperlyConfigured),
            ):
                conf.plans()


@override_settings(BUCLI_PLANS=PLANS)
class PlanOfASubscriptionTests(BucliTestCase):
    def setUp(self):
        super().setUp()
        self.billing = BillingAccount.objects.create(account=self.tenant, bucli_customer_id="cus_1")

    def store(self, *prices, **fields):
        items = [line(f"si_{n}", row) for n, row in enumerate(prices)]
        services.store_subscription(self.billing, subscription(items=items, **fields))
        self.billing.refresh_from_db()
        return self.billing.price_id, self.billing.plan

    def test_a_subscription_made_by_hand_gets_its_plan_from_the_webhook(self):
        """Its price is in no setting and is not on sale: that only matters to buy it."""
        made = subscription(items=[line("si_1", labelled("price_agreed"))])
        self.api.get(f"{API}/subscriptions/sub_1", json=made)
        with self.assertNoLogs(LOGGER, level="WARNING"):
            response = self.post_event(event("subscription.created", made))
        assert response.json() == {"received": True, "outcome": "applied"}
        self.billing.refresh_from_db()
        assert (self.billing.plan, self.billing.price_id) == ("business", "price_agreed")
        assert self.billing.items[0]["plan"] == "business"
        self.tenant.refresh_from_db()
        assert access.current_plan(self.tenant) == "business"

    def test_the_map_wins(self):
        assert self.store(labelled("price_pro", "business")) == ("price_pro", "pro")
        assert self.store(labelled("price_seat"), price("price_basic")) == ("price_basic", "basic")

    def test_the_first_price_that_names_a_plan_is_the_base(self):
        assert self.store(price("price_seat"), labelled("price_x"), labelled("price_y", "pro")) == (
            "price_x",
            "business",
        )
        assert [row["plan"] for row in self.billing.items] == [None, "business", "pro"]

    def test_a_label_fixed_later_applies_with_a_sync_though_the_subscription_did_not_change(self):
        stamp = "2026-12-01T21:00:00Z"
        with self.assertLogs(LOGGER, level="ERROR"):
            assert self.store(price("price_x"), updated=stamp) == ("price_x", "")
        fixed = subscription(items=[line("si_0", labelled("price_x"))], updated=stamp)
        self.api.get(f"{API}/subscriptions", json=page([fixed], "/v1/subscriptions"))
        assert services.sync(self.tenant).plan == "business"

    def test_what_names_no_allowed_plan_gives_none_and_is_an_error(self):
        for row in (
            price("price_x"),
            labelled("price_x", "enterprise"),
            labelled("price_x", "Business"),
            labelled("price_x", None),
            dict(price("price_x"), metadata=None),
        ):
            with self.subTest(price=row), self.assertLogs(LOGGER, level="ERROR") as logs:
                assert self.store(row) == ("price_x", "")
            assert "price_x of subscription sub_1" in logs.output[0]
            assert f"BillingAccount {self.billing.pk}" in logs.output[0]

    @override_settings(BUCLI_PRICE_PLANS={"price_pro": "pro", "price_seat": ""})
    def test_an_empty_plan_of_the_map_is_kept_as_before(self):
        with self.assertNoLogs(LOGGER, level="WARNING"):
            assert self.store(labelled("price_seat"), price("price_pro")) == ("price_pro", "pro")
        assert [row["plan"] for row in self.billing.items] == ["", "pro"]

    @override_settings(BUCLI_PRICE_PLANS={"price_pro": "pro", "price_seat": ""})
    def test_a_seat_of_the_map_never_takes_the_plan_away(self):
        seat = price("price_seat")
        assert self.store(seat, labelled("price_x")) == ("price_x", "business")
        assert self.store(labelled("price_x"), seat) == ("price_x", "business")
        assert self.store(seat, price("price_pro")) == ("price_pro", "pro")

    @override_settings(BUCLI_PLANS=None, BUCLI_PRICE_PLANS={"price_pro": "pro", "price_seat": ""})
    def test_with_only_the_map_the_first_of_it_sets_the_plan_as_before(self):
        assert self.store(price("price_seat"), price("price_pro")) == ("price_seat", "")
        assert self.store(price("price_pro"), price("price_seat")) == ("price_pro", "pro")

    def test_once_it_is_over_it_is_only_a_warning(self):
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.store(price("price_x"), status="canceled")
        assert [record.levelname for record in logs.records] == ["WARNING"]

    @override_settings(BUCLI_PLANS=None)
    def test_without_the_setting_the_metadata_is_never_read(self):
        with self.assertLogs(LOGGER, level="ERROR"):
            assert self.store(on_sale("price_x")) == ("price_x", "")


@override_settings(BUCLI_PLANS=PLANS)
class WhatAnAccountMayBuyTests(BucliTestCase):
    def setUp(self):
        super().setUp()
        self.billing = BillingAccount.objects.create(account=self.tenant, bucli_customer_id="cus_1")
        self.api.post(f"{API}/checkout_sessions", json=checkout_session(status="open", subscription_id=None))

    def prices(self, *rows):
        for row in rows:
            self.answer_price(row)

    def buy(self, *price_ids):
        what = {"items": list(price_ids)} if len(price_ids) > 1 else {"price_id": price_ids[0]}
        return services.start_checkout(self.tenant, success_url="https://app.co/ok", email="a@b.co", **what)

    def refused(self, *price_ids):
        before = len(self.api_calls("POST"))
        with pytest.raises(UnknownPrice):
            self.buy(*price_ids)
        assert len(self.api_calls("POST")) == before

    def test_prices_on_sale_with_their_seats(self):
        self.prices(on_sale("price_new"), dict(price("price_seat"), metadata={"bucli_checkout": "true"}))
        self.buy("price_new")
        assert json.loads(self.api_calls("POST")[0].request.body)["price"] == "price_new"
        self.buy("price_seat", "price_new")
        self.buy("price_pro", "price_seat")
        assert len(self.api_calls("POST")) == 3

    def test_a_price_of_the_map_is_read_only_to_know_it_is_not_private(self):
        self.buy("price_pro")
        assert [call.request.path_url for call in self.api_calls("GET")] == ["/v1/prices/price_pro"]
        self.buy("price_pro", "price_basic")
        self.answer_price(dict(price("price_pro"), private=True))
        self.refused("price_pro")
        self.refused("price_basic", "price_pro")

    @override_settings(BUCLI_PLANS=[])
    def test_with_only_the_map_any_price_beside_it_may_be_bought_unless_private(self):
        self.refused("price_new")
        assert not self.api_calls(), "no price of the map: refused before asking"
        self.buy("price_seat", "price_pro", *[f"price_{n}" for n in range(18)])
        self.answer_price(dict(price("price_seat"), private=True))
        self.refused("price_seat", "price_pro")
        self.answer_price(error("resource_missing"), status=404, price_id="price_gone")
        self.refused("price_pro", "price_gone")
        self.refused("price_pro", *[f"price_{n}" for n in range(20)])

    def test_a_private_price_is_never_sold_even_on_sale(self):
        """Bucli sells it only to the customer the merchant names; these services
        never know whether the id came from the browser."""
        self.prices(on_sale("price_agreed", private=True), on_sale("price_new"))
        self.refused("price_agreed")
        self.refused("price_new", "price_agreed")
        self.buy("price_new")
        self.prices(on_sale("price_new", private=False))
        self.buy("price_new")

    def test_a_price_that_only_gives_a_plan_is_private(self):
        for value in (None, "", "false", "1", "yes"):
            with self.subTest(value=value):
                self.prices(labelled("price_agreed", bucli_checkout=value))
                self.refused("price_agreed")

    def test_a_private_price_hides_behind_no_other(self):
        """Nor one with no plan, or one not allowed yet: a label, the map or
        ``BUCLI_PLANS`` may give it one later."""
        self.prices(on_sale("price_public", "basic"))
        for private in (
            labelled("price_agreed"),
            labelled("price_agreed", "enterprise"),
            price("price_agreed"),
            on_sale("price_agreed", "enterprise"),
        ):
            self.prices(private)
            for other in ("price_public", "price_basic"):
                with self.subTest(private=private["metadata"], other=other):
                    self.refused("price_agreed", other)
                    self.refused(other, "price_agreed")

    def test_only_seats_give_no_plan(self):
        self.prices(dict(price("price_seat"), metadata={"bucli_checkout": "true"}))
        self.refused("price_seat")
        with override_settings(BUCLI_PRICE_PLANS={"price_mapped": ""}):
            self.refused("price_mapped")
            self.refused("price_mapped", "price_seat")

    def test_an_archived_a_one_time_or_an_unknown_plan_price_is_refused(self):
        for row in (
            on_sale("price_x", active=False),
            on_sale("price_x", type="one_time"),
            on_sale("price_x", "enterprise"),
        ):
            with self.subTest(price=row):
                self.prices(row)
                self.refused("price_x")
                self.refused("price_pro", "price_x")

    def test_only_that_same_price_is_believed(self):
        self.answer_price(on_sale("price_other"), price_id="price_asked")
        self.refused("price_asked")
        self.prices(on_sale("price_asked", object="product"))
        self.refused("price_asked")

    def test_what_is_not_a_price_id_is_never_asked(self):
        for value in (
            "..",
            "../customers/cus_1",
            "cus_1",
            "price_",
            "price_a-b",
            "price_../customers/cus_1",
            "price_x\n",
            "price_\ud800",
            "price_" + "x" * 59,
        ):
            with self.subTest(value=ascii(value)):
                self.refused(value)
                self.refused("price_new", value)
        assert not self.api_calls()

    def test_a_long_list_is_refused_before_asking(self):
        self.refused(*[f"price_{n}" for n in range(21)])
        assert not self.api_calls()

    def test_a_missing_price_is_refused_and_a_failure_is_a_failure(self):
        self.answer_price(error("resource_missing"), status=404, price_id="price_gone")
        self.refused("price_gone")
        self.refused("price_pro", "price_gone")
        self.answer_price(error("api_error", type_="api_error"), status=503, price_id="price_down")
        self.answer_price(error("parameter_invalid"), status=400, price_id="price_odd")
        for price_id in ("price_down", "price_odd"):
            with self.subTest(price_id=price_id), pytest.raises(BucliError):
                self.buy(price_id)
        assert not self.api_calls("POST")


@override_settings(BUCLI_PLANS=PLANS)
class PlanChangeTests(BucliTestCase):
    def setUp(self):
        super().setUp()
        self.billing = BillingAccount.objects.create(
            account=self.tenant, bucli_customer_id="cus_1", bucli_subscription_id="sub_1", status="active"
        )
        for row in (labelled("price_agreed"), on_sale("price_new", "pro")):
            self.answer_price(row)

    def has(self, *prices):
        items = [line(f"si_{n}", row) for n, row in enumerate(prices)]
        self.api.upsert("GET", f"{API}/subscriptions/sub_1", json=subscription(items=items))

    def test_to_a_price_marked_private_is_refused_also_from_the_map(self):
        self.has(price("price_pro"))
        for private in (on_sale("price_new", "pro", private=True), dict(price("price_basic"), private=True)):
            self.answer_price(private)
            for change in (services.change_plan, services.preview_plan_change):
                with self.subTest(price=private["id"], change=change.__name__), pytest.raises(UnknownPrice):
                    change(self.tenant, private["id"])
        assert not self.api_calls("PATCH") and not self.api_calls("POST")

    @override_settings(BUCLI_PLANS=None)
    def test_without_the_setting_a_private_price_of_the_map_is_refused_too(self):
        self.has(price("price_pro"))
        self.answer_price(dict(price("price_basic"), private=True))
        for change in (services.change_plan, services.preview_plan_change):
            with self.subTest(change=change.__name__), pytest.raises(UnknownPrice):
                change(self.tenant, "price_basic")
        assert not self.api_calls("PATCH") and not self.api_calls("POST")

    def test_to_a_private_price_is_refused(self):
        for change in (services.change_plan, services.preview_plan_change):
            with pytest.raises(UnknownPrice):
                change(self.tenant, "price_agreed")
        assert not self.api_calls("PATCH") and not self.api_calls("POST")

    def test_from_a_private_price_the_item_of_the_plan_changes(self):
        self.has(price("price_seat"), labelled("price_agreed"))
        self.api.post(f"{API}/subscriptions/sub_1/preview", json={"object": "subscription_quote", "amount": 0})
        services.preview_plan_change(self.tenant, "price_new")
        assert json.loads(self.api_calls("POST")[0].request.body)["items"] == [
            {"id": "si_0", "price": "price_seat", "quantity": 1},
            {"id": "si_1", "price": "price_new", "quantity": 1},
        ]

        def changed(request):
            self.has(price("price_seat"), on_sale("price_new", "pro"))
            return 200, {}, json.dumps(line("si_1", on_sale("price_new", "pro")))

        self.api.add_callback("PATCH", f"{API}/subscription_items/si_1", callback=changed)
        assert services.change_plan(self.tenant, "price_new").plan == "pro"
        [sent] = self.api_calls("PATCH")
        assert json.loads(sent.request.body)["price"] == "price_new"

    def test_it_never_hands_the_plan_to_another_item(self):
        """The map's price set the plan. Out of it, a private item (there
        already, or assigned by hand) would come first."""
        self.has(labelled("price_agreed"), price("price_basic"))
        for change in (services.change_plan, services.preview_plan_change):
            with pytest.raises(BillingStateError, match="Otro ítem"):
                change(self.tenant, "price_new")
        assert not self.api_calls("PATCH") and not self.api_calls("POST")

        # To another price of the map, the plan stays in its item.
        self.api.patch(f"{API}/subscription_items/si_1", json=line("si_1", price("price_pro")))
        services.change_plan(self.tenant, "price_pro")
        assert len(self.api_calls("PATCH")) == 1

    def test_it_never_turns_the_seats_into_plans(self):
        """No item gives a plan (a label mistyped, not allowed yet): the first
        one is the seats, and a change would charge one plan per seat."""
        seats, old = dict(line("si_0", price("price_seat")), quantity=3), line("si_1", labelled("price_old", "legacy"))
        self.api.get(f"{API}/subscriptions/sub_1", json=subscription(items=[seats, old]))
        for mapped in ({}, {"price_seat": ""}):
            for change in (services.change_plan, services.preview_plan_change):
                with (
                    self.subTest(mapped=mapped, change=change.__name__),
                    override_settings(BUCLI_PRICE_PLANS=mapped),
                    pytest.raises(BillingStateError, match="Ningún ítem"),
                ):
                    change(self.tenant, "price_new")
        assert not self.api_calls("PATCH") and not self.api_calls("POST")

    @override_settings(BUCLI_PRICE_PLANS={"price_basic": "basic", "price_seat": ""})
    def test_a_seat_of_the_map_does_not_stop_the_change(self):
        self.has(price("price_seat"), price("price_basic"))
        self.api.patch(f"{API}/subscription_items/si_1", json=line("si_1", on_sale("price_new", "pro")))
        services.change_plan(self.tenant, "price_new")
        assert len(self.api_calls("PATCH", "/subscription_items/si_1")) == 1
