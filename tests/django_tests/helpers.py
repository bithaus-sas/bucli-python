import json
import re

import responses
from django.test import TestCase

from bucli import Webhook

from factories import API, price
from tenants.models import Tenant

PRICE_URL = re.compile(rf"{re.escape(API)}/prices/([^/?]+)")

WEBHOOK_URL = "/webhooks/bucli/"
SECRET = "whsec_saas"


class BucliTestCase(TestCase):
    """A tenant, a ``responses`` mock of the API (nothing leaves the machine)."""

    def setUp(self):
        super().setUp()
        self.api = responses.RequestsMock(assert_all_requests_are_fired=False)
        self.api.start()
        self.addCleanup(self.api.stop)
        self.addCleanup(self.api.reset)
        self.tenant = Tenant.objects.create(name="Tienda Ana")
        #: ``GET /prices/{id}`` answers: ``id -> (status, body)``; any other id is a
        #: plain public price (``factories.price``).
        self.price_answers = {}
        self.api.add_callback("GET", PRICE_URL, callback=self._answer_price)

    def _answer_price(self, request):
        price_id = PRICE_URL.match(request.url).group(1)
        status, body = self.price_answers.get(price_id, (200, price(price_id)))
        return status, {}, json.dumps(body)

    def answer_price(self, body, *, status=200, price_id=None):
        """What Bucli answers for that price (``body["id"]`` unless ``price_id``)."""
        self.price_answers[price_id or body["id"]] = (status, body)

    def api_calls(self, method=None, path=None):
        return [
            call
            for call in self.api.calls
            if (method is None or call.request.method == method)
            and (path is None or call.request.path_url.split("?")[0] == "/v1" + path)
        ]

    def post_event(self, event, *, secret=SECRET, timestamp=None, header=None):
        body = json.dumps(event).encode()
        signature = header if header is not None else Webhook.generate_test_header(body, secret, timestamp=timestamp)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                WEBHOOK_URL, data=body, content_type="application/json", HTTP_BUCLI_SIGNATURE=signature
            )
