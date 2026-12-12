"""Provider cooldown behavior after repeated failures."""
from unittest.mock import patch


def verify_repeat_cooldown(test):
    from core import model_call_health as health
    with patch.object(health.time,'monotonic',return_value=100):
        health.record_provider_run_result('repeated','payment_failure')
        test.assertFalse(health.admit_provider_probe('repeated'))
    with patch.object(health.time,'monotonic',return_value=281):
        test.assertTrue(health.admit_provider_probe('repeated'))
        health.record_provider_run_result('repeated','payment_failure')
        test.assertFalse(health.admit_provider_probe('repeated'))
    with patch.object(health.time,'monotonic',return_value=462):
        test.assertTrue(health.admit_provider_probe('repeated'))
        health.record_provider_run_result('repeated','success')
        health.record_provider_run_result('repeated','payment_failure')
    with patch.object(health.time,'monotonic',return_value=643):
        test.assertTrue(health.admit_provider_probe('repeated'))
