import inspect

from django.test import SimpleTestCase

from ops import ratelimit


class RatelimitDefaultTests(SimpleTestCase):
    def test_default_limit_is_module_constant(self):
        self.assertEqual(inspect.signature(ratelimit.allow).parameters['limit'].default, ratelimit.LIMIT)
