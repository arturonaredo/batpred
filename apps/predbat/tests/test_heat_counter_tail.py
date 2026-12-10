"""Recorder read-through tests for a lagging heat meter history."""

import unittest
from datetime import datetime, timedelta, timezone

from fetch import reconcile_heat_counter


class HeatCounterTailTests(unittest.TestCase):
    """Only a contiguous, matching Recorder tail may repair a stale cache."""

    def test_tail(self):
        """Check exact proof, cache lag, missing rows, reset and conflicting timestamps."""
        sensor = "sensor.heat"
        start = datetime(2026, 12, 10, 22, 39, 40, tzinfo=timezone.utc)

        def row(seconds, value):
            """Produce a timestamped full Recorder row."""
            return dict(entity_id=sensor, last_updated=(start + timedelta(seconds=seconds)).isoformat(), state=value, attributes={"unit_of_measurement": "kWh"})

        anchor, current = row(0, "4642.75"), row(11.45, "4642.76")
        for rows, expected in [
            ([anchor, current], True),
            ([anchor, row(2628.269762, "4642.76")], True),
            ([anchor], False),
            ([current], False),
            ([anchor, row(5, "unavailable"), current], False),
            ([anchor, row(5, "0"), current], False),
            ([anchor, row(11, current["state"])], False),
            ([anchor, current, current], False),
            ([anchor, dict(current, entity_id="sensor.other")], False),
        ]:
            with self.subTest(rows=rows):
                live = rows[-1] if expected else current
                result = reconcile_heat_counter(lambda *args: [rows], sensor, start, 4642.75, live)
                self.assertEqual(result, [live] if expected else [])
