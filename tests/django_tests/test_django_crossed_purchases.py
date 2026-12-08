"""A purchase made with an account's e-mail but not by the account (a payment
link, a ``pk_`` checkout): Bucli puts it on the account's customer, and it must
never replace the plan the account pays for."""

from bucli.contrib.django import services
from bucli.contrib.django.models import BillingAccount

from factories import API, checkout_session, error, event, item, page, subscription
from helpers import BucliTestCase
from tenants.models import Tenant


def basic(sub_id, status="active", label=None):
    sub = subscription(sub_id, status=status, items=[item(f"si_{sub_id}", "price_basic", subscription_id=sub_id)])
    return dict(sub, metadata={"bucli_account": label}) if label else sub


class CrossedPurchaseTests(BucliTestCase):
    def setUp(self):
        super().setUp()
        self.label = f"tenants.tenant:{self.tenant.pk}"
        self.billing = BillingAccount.objects.create(
            account=self.tenant,
            bucli_customer_id="cus_1",
            bucli_subscription_id="sub_1",
            status="active",
            price_id="price_pro",
            plan="pro",
        )

    def own(self, status="active"):
        return dict(subscription("sub_1", status=status), metadata={"bucli_account": self.label})

    def receive(self, event_type, sub, event_id):
        self.api.upsert("GET", f"{API}/subscriptions/{sub['id']}", json=sub)
        return self.post_event(event(event_type, sub, event_id=event_id)).json()["outcome"]

    def assert_plan(self, sub_id, status, plan):
        self.billing.refresh_from_db()
        assert (self.billing.bucli_subscription_id, self.billing.status, self.billing.plan) == (sub_id, status, plan)

    def test_a_purchase_with_the_account_s_email_never_replaces_its_plan(self):
        assert self.receive("subscription.created", basic("sub_x"), "evt_1") == "not_tracked"
        self.assert_plan("sub_1", "active", "pro")
        assert self.receive("subscription.canceled", basic("sub_x", "canceled"), "evt_2") == "not_tracked"
        self.assert_plan("sub_1", "active", "pro")

    def test_nor_its_checkout_without_a_reference(self):
        """A ``pk_`` checkout or a payment link cannot set ``client_reference_id``."""
        self.api.get(f"{API}/checkout_sessions/cs_x", json=checkout_session("cs_x", subscription_id="sub_x"))
        self.api.get(f"{API}/subscriptions/sub_x", json=basic("sub_x"))
        response = self.post_event(
            event("checkout.session.completed", checkout_session("cs_x", subscription_id="sub_x"))
        )
        assert response.json()["outcome"] == "not_tracked"
        self.assert_plan("sub_1", "active", "pro")

    def test_nor_one_labeled_for_another_account(self):
        other = Tenant.objects.create(name="Otra")
        sub = basic("sub_x", label=f"tenants.tenant:{other.pk}")
        assert services.store_subscription(self.billing, sub) == "not_tracked"
        self.assert_plan("sub_1", "active", "pro")

    def test_the_account_s_own_new_subscription_still_replaces_it(self):
        assert self.receive("subscription.created", basic("sub_2", label=self.label), "evt_1") == "applied"
        self.assert_plan("sub_2", "active", "basic")

    def test_an_account_without_a_running_plan_is_linked_by_its_customer(self):
        """Who comes back through a payment link after canceling."""
        BillingAccount.objects.filter(pk=self.billing.pk).update(status="canceled")
        assert self.receive("subscription.created", basic("sub_x"), "evt_1") == "applied"
        self.assert_plan("sub_x", "active", "basic")

    def test_a_sync_gives_the_account_back_its_own_subscription(self):
        """An account crossed before this version: ``bucli_sync`` repairs it."""
        BillingAccount.objects.filter(pk=self.billing.pk).update(
            bucli_subscription_id="sub_x", price_id="price_basic", plan="basic"
        )
        self.api.get(f"{API}/subscriptions", json=page([basic("sub_x"), self.own()], "/v1/subscriptions"))
        services.sync(self.tenant)
        self.assert_plan("sub_1", "active", "pro")

    def test_a_sync_believes_bucli_over_a_stale_local_copy(self):
        """The local copy says active, Bucli says canceled: a missed webhook."""
        self.api.get(f"{API}/subscriptions", json=page([self.own("canceled"), basic("sub_x")], "/v1/subscriptions"))
        services.sync(self.tenant)
        self.assert_plan("sub_x", "active", "basic")

    def test_a_sync_never_picks_a_subscription_labeled_for_another_account(self):
        other = Tenant.objects.create(name="Otra")
        BillingAccount.objects.filter(pk=self.billing.pk).update(bucli_subscription_id="", status="", plan="")
        foreign = basic("sub_o", label=f"tenants.tenant:{other.pk}")
        self.api.get(f"{API}/subscriptions", json=page([foreign], "/v1/subscriptions"))
        services.sync(self.tenant)
        self.assert_plan("", "", "")

    def test_nor_replaces_a_plan_paused_waiting_or_late(self):
        for status in ("trialing", "past_due", "paused", "incomplete"):
            with self.subTest(status=status):
                BillingAccount.objects.filter(pk=self.billing.pk).update(bucli_subscription_id="sub_1", status=status)
                self.billing.refresh_from_db()
                assert services.store_subscription(self.billing, basic("sub_x")) == "not_tracked"
                self.assert_plan("sub_1", status, "pro")

    def test_an_unlabeled_own_subscription_comes_back_after_a_pause(self):
        """The account's own legacy subscription (no label) is paused, someone
        buys with its e-mail, the pause ends and that someone cancels."""
        BillingAccount.objects.filter(pk=self.billing.pk).update(status="paused")
        legacy = subscription("sub_1")
        assert self.receive("subscription.created", basic("sub_x"), "evt_1") == "not_tracked"
        assert self.receive("subscription.updated", legacy, "evt_2") == "applied"
        assert self.receive("subscription.canceled", basic("sub_x", "canceled"), "evt_3") == "not_tracked"
        self.assert_plan("sub_1", "active", "pro")

    def test_a_label_written_another_way_still_names_the_account(self):
        pk = self.tenant.pk
        for label in (f"Tenants.Tenant:{pk}", f"tenants.tenant:0{pk}"):
            with self.subTest(label=label):
                assert services.names_account(label, self.billing)
                sub = dict(basic("sub_2"), metadata={"bucli_account": label})
                assert services.store_subscription(self.billing, sub) == "applied"
                BillingAccount.objects.filter(pk=self.billing.pk).update(bucli_subscription_id="sub_1", status="active")
                self.billing.refresh_from_db()
        for label in (f"tenants.other:{pk}", f"tenants.tenant:{pk}0", "tenants.tenant:x", f"{pk}", ""):
            with self.subTest(label=label):
                assert not services.names_account(label, self.billing)

    def test_a_sync_whose_tracked_subscription_is_gone_takes_another(self):
        self.api.get(f"{API}/subscriptions", json=page([basic("sub_x")], "/v1/subscriptions"))
        self.api.get(f"{API}/subscriptions/sub_1", status=404, json=error("resource_missing"))
        services.sync(self.tenant)
        self.assert_plan("sub_x", "active", "basic")

    def test_a_sync_keeps_a_paused_plan_over_someone_else_s(self):
        """The local copy still says active (a missed webhook): the tracked one is refreshed."""
        legacy = subscription("sub_1", status="paused")
        self.api.get(f"{API}/subscriptions", json=page([basic("sub_x"), legacy], "/v1/subscriptions"))
        services.sync(self.tenant)
        self.assert_plan("sub_1", "paused", "pro")
