import unittest
from datetime import datetime, timezone

from iot_driver_copilot.huawei_sun_2000_solar_inverter.driver import cloud_delivery_status


class CloudDeliveryHealthTests(unittest.TestCase):
    def test_upload_failure_with_pending_spool_is_degraded(self):
        status = cloud_delivery_status({"spool_pending": 10, "consecutive_upload_failures": 3,
                                        "spool_oldest_at": "2026-10-30T00:00:00Z",
                                        "spool_last_drain_error": "HTTP 400"},
                                       datetime(2026, 10, 30, 1, tzinfo=timezone.utc))
        self.assertEqual(status["status"], "degraded")
        self.assertEqual(status["pending"], 10)
        self.assertEqual(status["oldest_age_seconds"], 3600)

    def test_recent_pending_without_verified_upload_is_buffering(self):
        status = cloud_delivery_status({"spool_pending": 2, "consecutive_upload_failures": 0,
                                        "spool_oldest_at": "2026-10-30T00:00:00Z"},
                                       datetime(2026, 10, 30, 0, 5, tzinfo=timezone.utc))
        self.assertEqual(status["status"], "buffering")

    def test_never_uploaded_empty_queue_is_unknown(self):
        self.assertEqual(cloud_delivery_status({})['status'], 'unknown')

    def test_failure_reasons_identify_independent_dimensions(self):
        for key, reason in (('spool_acknowledged', 'verified readback'),
                            ('spool_quarantined', 'repair'),
                            ('consecutive_upload_failures', 'Upload failures')):
            status = cloud_delivery_status({key: 1})
            self.assertEqual(status['status'], 'degraded')
            self.assertIn(reason, status['reason'])

    def test_empty_spool_after_recovery_is_healthy(self):
        status = cloud_delivery_status({"spool_pending": 0, "consecutive_upload_failures": 0,
                                        "spool_oldest_at": None,
                                        "last_successful_upload_at": "2026-10-30T00:00:00Z"},
                                       datetime(2026, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(status["status"], "healthy")


if __name__ == "__main__":
    unittest.main()
