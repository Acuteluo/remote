#!/usr/bin/env python3
"""Offline regression checks for traffic_history.py (standard library only)."""

from datetime import date, datetime, time, timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import meow_relay as relay
import traffic_history


class TrafficHistoryCheck(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        self.data_patch = patch.object(relay, "DATA", self.data)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)
        self.cfg = {
            "host": "server-a.example", "user": "tester", "port": 22,
            "interface": "eth0", "enabled": True, "price": 0.8,
        }
        self.db = traffic_history.open_history(self.cfg)
        self.addCleanup(self.db.close)

    def rows(self):
        return self.db.execute(
            "SELECT minute, day, hour, tx, rx, seconds FROM usage ORDER BY minute"
        ).fetchall()

    def test_record_splits_at_minute_boundary_and_conserves_bytes(self):
        traffic_history.record(self.db, 59, 61, 10, 5)

        rows = self.rows()
        self.assertEqual([row[0] for row in rows], [0, 60])
        self.assertEqual([row[3] for row in rows], [5, 5])
        self.assertEqual([row[4] for row in rows], [2, 3])
        self.assertEqual(sum(row[5] for row in rows), 2)
        self.assertEqual((sum(row[3] for row in rows), sum(row[4] for row in rows)), (10, 5))

    def test_record_splits_across_local_midnight(self):
        midnight = datetime.combine(date.today(), time.min).timestamp()
        traffic_history.record(self.db, midnight - 1, midnight + 1, 10, 8)

        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([row[1] for row in rows], [
            (date.today() - timedelta(days=1)).isoformat(), date.today().isoformat()
        ])
        self.assertEqual([row[2] for row in rows], [23, 0])
        self.assertEqual([row[3] for row in rows], [5, 5])
        self.assertEqual([row[4] for row in rows], [4, 4])

    def test_counter_reset_and_long_missing_interval_are_skipped(self):
        traffic_history.record(self.db, 100, 105, -20, 30)
        traffic_history.record(self.db, 200, 200 + 3 * traffic_history.INTERVAL + 1, 20, 30)

        self.assertEqual(self.rows(), [])

    def test_query_aggregates_week_days_and_selects_day_hour(self):
        today = date.today()

        def insert(day, hour, minute, tx, rx, seconds=60):
            local = datetime.combine(day, time(hour, minute))
            stamp = int(local.timestamp() // 60) * 60
            self.db.execute(
                "INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?)",
                (stamp, day.isoformat(), hour, tx, rx, seconds),
            )

        insert(today - timedelta(days=6), 23, 0, 1, 2)
        chosen = today - timedelta(days=1)
        insert(chosen, 9, 5, 10, 20, 30)
        insert(chosen, 9, 50, 3, 4, 30)
        insert(chosen, 10, 0, 7, 8)
        insert(today, 12, 0, 100, 200)

        now = datetime.combine(today, time(12, 30)).timestamp()
        result = traffic_history.query(
            self.db, {"day": [chosen.isoformat()], "hour": ["9"]}, now
        )

        days = {row[0]: row[1:] for row in result["days"]}
        self.assertEqual(len(result["days"]), 7)
        self.assertEqual(days[(today - timedelta(days=6)).isoformat()], [1, 2, 60.0])
        self.assertEqual(days[chosen.isoformat()], [20, 32, 120.0])
        self.assertEqual(days[today.isoformat()], [100, 200, 60.0])
        self.assertEqual(result["day"], chosen.isoformat())
        self.assertEqual(result["hour"], 9)
        self.assertEqual(result["hours"][9], ["09:00", 13, 24, 60.0])
        self.assertEqual(result["hours"][10], ["10:00", 7, 8, 60.0])
        self.assertEqual(result["minutes"][5], ["09:05", 10, 20, 30.0])
        self.assertEqual(result["minutes"][50], ["09:50", 3, 4, 30.0])

    def test_disabled_traffic_snapshot_does_not_read_ssh_counters(self):
        disabled = dict(self.cfg, enabled=False)
        with patch.object(relay, "load", return_value=disabled), \
                patch.object(relay, "counters", side_effect=AssertionError("SSH counter access")) as counters, \
                patch.dict(relay._TRAFFIC_CACHE, {"at": 0.0, "val": None}, clear=True):
            result = relay.traffic_snapshot()

        self.assertEqual(result, {"ok": False, "disabled": True})
        counters.assert_not_called()

    def test_history_database_is_isolated_by_server_identity(self):
        other = dict(self.cfg, host="server-b.example")
        first = traffic_history.open_history(self.cfg)
        second = traffic_history.open_history(other)
        try:
            self.assertNotEqual(first.execute("PRAGMA database_list").fetchone()[2],
                                second.execute("PRAGMA database_list").fetchone()[2])
        finally:
            first.close()
            second.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
