"""Temporary EV consent is a runtime lease, never durable authority."""

from datetime import datetime, timedelta, timezone
from importlib import import_module, util
from types import SimpleNamespace
import unittest


class CarChargingConsentTests(unittest.TestCase):
    """Test expiry and revocation without Home Assistant or actuator access."""

    def consent_module(self):
        """Load the real consent contract, failing as an assertion while it is unimplemented."""
        spec = util.find_spec("car_charging_consent")
        self.assertIsNotNone(spec, "manual EV consent module is missing")
        return import_module("car_charging_consent")

    def test_manual_consent_expires_and_can_be_revoked(self):
        """Consent is present before its deadline, expires exactly on it, and can be cleared."""
        consent = self.consent_module()
        base = SimpleNamespace()
        now = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)

        token = consent.grant_manual_consent(base, 60, now=now)

        self.assertIsInstance(token, str)
        self.assertTrue(token)
        self.assertEqual(consent.current_manual_consent(base, now), {"id": token, "expires_at": now + timedelta(hours=1)})
        self.assertIsNone(consent.current_manual_consent(base, now + timedelta(hours=1)))

        consent.grant_manual_consent(base, 60, now=now)
        consent.revoke_manual_consent(base)
        self.assertIsNone(consent.current_manual_consent(base, now))

    def test_manual_consent_rejects_unbounded_or_invalid_duration(self):
        """A missing, non-finite, boolean, or out-of-range lifetime grants no authority."""
        consent = self.consent_module()
        base = SimpleNamespace()
        now = datetime(2026, 12, 29, 21, 0, tzinfo=timezone.utc)

        for minutes in (True, 0, 4, 721, float("nan")):
            with self.subTest(minutes=minutes):
                with self.assertRaises(ValueError):
                    consent.grant_manual_consent(base, minutes, now=now)
                self.assertIsNone(consent.current_manual_consent(base, now))

    def test_native_consent_and_energy_controls_have_safe_defaults(self):
        """The explicit consent is off by default and the AC target is bounded at 22 kWh."""
        from unit_test import create_predbat

        base = create_predbat()
        consent = base.config_index.get("car_charging_manual_consent")
        duration = base.config_index.get("car_charging_manual_consent_minutes")
        energy = base.config_index.get("car_charging_ac_energy_kwh")

        self.assertIsNotNone(consent, "manual consent switch is not exposed")
        self.assertEqual(consent["type"], "switch")
        self.assertFalse(consent["default"])
        self.assertFalse(consent["save"])
        self.assertFalse(consent["restore"])
        self.assertIsNotNone(duration, "consent expiry control is not exposed")
        self.assertEqual((duration["min"], duration["max"], duration["default"]), (5, 720, 480))
        self.assertIsNotNone(energy, "AC energy target control is not exposed")
        self.assertEqual((energy["min"], energy["max"], energy["default"]), (1, 22, 22))


def run_car_charging_consent_tests(base):
    """Expose consent lifecycle tests through the native suite."""
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(CarChargingConsentTests))
    return not result.wasSuccessful()
