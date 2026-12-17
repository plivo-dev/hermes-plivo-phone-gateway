"""Whether a call this plugin answers is one the gateway will also serve.

Two checks decide that, the answer webhook here and Hermes' own authorization on
every turn. When the first says yes and the second says no, the call connects and
every reply is dropped, so the caller hears silence. These tests run Hermes' real
check, because stubbing it is how two such disagreements shipped.
"""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from gateway.authz_mixin import GatewayAuthorizationMixin
from gateway.config import Platform
from gateway.platform_registry import PlatformEntry, platform_registry
from gateway.session import SessionSource

from hermes_plivo_voice import adapter

CALLER = "14155550100"  # bare, the way Plivo reports it
STRANGER = "14155559999"
DIALLED = "919448678165"
_VARIABLES = (
    "PLIVO_VOICE_ALLOWED_USERS", "PLIVO_VOICE_ALLOWED_DESTINATIONS",
    "GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS",
)


class _Runner(GatewayAuthorizationMixin):
    """The gateway's authorization, holding only this plugin's adapter."""

    def __init__(self, voice):
        self._voice = voice
        self.config = SimpleNamespace(platforms={})
        self.pairing_store = None

    def _authorization_adapter(self, platform, profile=None):
        return self._voice

    def _delivery_adapter_for(self, source):
        return self._voice

    def _adapter_profile_for_source(self, source):
        return None


class AgreementTests(unittest.TestCase):
    def setUp(self):
        declared = {}
        adapter.register(SimpleNamespace(register_platform=lambda **kw: declared.update(kw)))
        before = platform_registry.get(adapter.PLATFORM_NAME)
        platform_registry.register(PlatformEntry(source="plugin", **declared))
        self.addCleanup(self._restore, before)

    @staticmethod
    def _restore(before):
        platform_registry.unregister(adapter.PLATFORM_NAME)
        if before is not None:
            platform_registry.register(before)

    def _verdicts(self, number, *, outbound=False, **settings):
        """(this plugin's answer, the gateway's answer) for one call."""
        env = {k: v for k, v in os.environ.items() if k not in _VARIABLES}
        env.update(settings)
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
        ):
            voice = adapter.PlivoVoiceAdapter(SimpleNamespace(extra={}))
            source = SessionSource(
                platform=Platform(adapter.PLATFORM_NAME), chat_id="cu-1",
                chat_type="voice", user_id=number,
            )
            return (
                voice._caller_allowed(number, outbound=outbound),
                _Runner(voice)._is_user_authorized(source),
            )

    def test_an_entry_with_a_leading_plus_is_served(self):
        self.assertEqual(
            self._verdicts(CALLER, PLIVO_VOICE_ALLOWED_USERS=f"+{CALLER}"), (True, True))

    def test_a_digits_only_entry_is_served(self):
        self.assertEqual(
            self._verdicts(CALLER, PLIVO_VOICE_ALLOWED_USERS=CALLER), (True, True))

    def test_a_caller_who_is_not_listed_is_refused_by_both(self):
        self.assertEqual(
            self._verdicts(STRANGER, PLIVO_VOICE_ALLOWED_USERS=f"+{CALLER}"), (False, False))

    def test_with_no_list_at_all_both_refuse(self):
        """The gateway always refused here. Saying yes first is what made it silent."""
        self.assertEqual(self._verdicts(CALLER), (False, False))

    def test_a_gateway_open_to_everyone_is_open_here_too(self):
        self.assertEqual(
            self._verdicts(CALLER, GATEWAY_ALLOW_ALL_USERS="true"), (True, True))

    def test_a_caller_on_the_shared_gateway_list_is_served(self):
        self.assertEqual(
            self._verdicts(CALLER, GATEWAY_ALLOWED_USERS=f"42,{CALLER}"), (True, True))
        self.assertEqual(
            self._verdicts(STRANGER, GATEWAY_ALLOWED_USERS=f"42,{CALLER}"), (False, False))

    def test_the_shared_list_does_not_lock_out_this_plugins_own(self):
        """Telegram ids in the shared list, phone numbers in this one."""
        self.assertEqual(
            self._verdicts(
                CALLER, PLIVO_VOICE_ALLOWED_USERS=f"+{CALLER}", GATEWAY_ALLOWED_USERS="42"),
            (True, True))

    def test_an_outbound_call_is_served_when_only_destinations_are_listed(self):
        self.assertEqual(
            self._verdicts(
                DIALLED, outbound=True, PLIVO_VOICE_ALLOWED_DESTINATIONS=f"+{DIALLED}"),
            (True, True))

    def test_an_outbound_call_is_served_when_both_lists_are_set(self):
        self.assertEqual(
            self._verdicts(
                DIALLED, outbound=True, PLIVO_VOICE_ALLOWED_USERS=CALLER,
                PLIVO_VOICE_ALLOWED_DESTINATIONS=DIALLED),
            (True, True))

    def test_a_destination_still_cannot_dial_in(self):
        """The gateway's list is wider than inbound, so this plugin has to refuse."""
        self.assertFalse(
            self._verdicts(
                DIALLED, PLIVO_VOICE_ALLOWED_USERS=CALLER,
                PLIVO_VOICE_ALLOWED_DESTINATIONS=DIALLED)[0])
        self.assertFalse(
            self._verdicts(DIALLED, PLIVO_VOICE_ALLOWED_DESTINATIONS=DIALLED)[0])


if __name__ == "__main__":
    unittest.main()
