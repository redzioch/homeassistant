import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

MODULE_FILE = Path(__file__).resolve().parents[1] / "vehicle_state.py"
spec = importlib.util.spec_from_file_location("tronity_vehicle_state", MODULE_FILE)
vs = importlib.util.module_from_spec(spec)
sys.modules["tronity_vehicle_state"] = vs
spec.loader.exec_module(vs)

T0 = datetime(2026, 12, 7, 18, 0, tzinfo=timezone.utc)
LAT, LON = 52.0, 21.0
# About 0.0018 degrees of latitude is 200 m.
STEP = 0.0018


def ms(dt):
    return int(dt.timestamp() * 1000)


def record(minutes, odometer=1000, lat=LAT, lon=LON, plugged=False, **extra):
    data = {
        "odometer": odometer,
        "range": 200,
        "level": 50,
        "charging": "Disconnected",
        "plugged": plugged,
        "chargerPower": 0,
        "chargeRemainingTime": None,
        "latitude": lat,
        "longitude": lon,
        "status": None,
        "timestamp": ms(T0 + timedelta(minutes=minutes)),
        "lastUpdate": ms(T0 + timedelta(minutes=minutes)),
    }
    data.update(extra)
    return data


def feed(tracker, data, minutes_after_record=0.5):
    record_time = vs.parse_time(data.get("timestamp")) if data else None
    now = (record_time or T0) + timedelta(minutes=minutes_after_record)
    return tracker.update(data, now)


class TestParsing(unittest.TestCase):
    def test_parse_time_variants(self):
        self.assertEqual(vs.parse_time(ms(T0)), T0)
        self.assertEqual(vs.parse_time(T0.timestamp()), T0)
        self.assertEqual(vs.parse_time("2026-12-07T18:00:00.000Z"), T0)
        self.assertEqual(vs.parse_time(str(ms(T0))), T0)
        for bad in (None, 0, -5, False, True, "", "nonsense", float("nan"), {}):
            self.assertIsNone(vs.parse_time(bad), bad)

    def test_to_float_does_not_turn_missing_into_zero(self):
        self.assertIsNone(vs.to_float(None))
        self.assertIsNone(vs.to_float(False))
        self.assertIsNone(vs.to_float("abc"))
        self.assertEqual(vs.to_float(0), 0.0)
        self.assertEqual(vs.to_float("52.1"), 52.1)

    def test_to_bool(self):
        self.assertIsNone(vs.to_bool(None))
        self.assertIsNone(vs.to_bool("maybe"))
        self.assertFalse(vs.to_bool(0))
        self.assertFalse(vs.to_bool(False))
        self.assertTrue(vs.to_bool("true"))

    def test_snapshot_ignores_invalid_position(self):
        self.assertFalse(vs.Snapshot.from_record(record(0, lat=0, lon=0)).has_position)
        self.assertFalse(vs.Snapshot.from_record(record(0, lat=None)).has_position)
        self.assertFalse(vs.Snapshot.from_record(record(0, lat=123.0)).has_position)
        self.assertTrue(vs.Snapshot.from_record(record(0, lat="52.0", lon="21.0")).has_position)


class TestStateMachine(unittest.TestCase):
    def setUp(self):
        self.tracker = vs.VehicleStateTracker(
            vs.TrackerConfig(move_threshold_m=150, trip_end_timeout=600, stale_after=900)
        )

    def test_no_data_is_none(self):
        # None is shown by Home Assistant as its own "unknown" state.
        self.assertIsNone(self.tracker.update(None, T0))
        self.assertIsNone(self.tracker.update({}, T0))
        self.assertIsNone(self.tracker.data_fresh)

    def test_state_names_do_not_clash_with_ha_states(self):
        for reserved in ("unknown", "unavailable"):
            self.assertNotIn(reserved, vs.VEHICLE_STATES)

    def test_first_record_unplugged_is_undetermined(self):
        self.assertEqual(feed(self.tracker, record(0)), vs.STATE_UNDETERMINED)
        self.assertIsNone(self.tracker.moving)

    def test_first_record_plugged_is_parked(self):
        self.assertEqual(feed(self.tracker, record(0, plugged=True)), vs.STATE_PARKED)

    def test_stale_record_is_stale(self):
        self.assertEqual(
            feed(self.tracker, record(0), minutes_after_record=20), vs.STATE_STALE
        )
        self.assertFalse(self.tracker.data_fresh)

    def test_parked_car_stays_parked_when_records_stop(self):
        # Brands that send no records while the car sleeps must not show stale at night.
        feed(self.tracker, record(0, plugged=True))
        self.assertEqual(
            self.tracker.update(None, T0 + timedelta(hours=8)), vs.STATE_PARKED
        )
        self.assertFalse(self.tracker.data_fresh)

    def test_moving_car_turns_stale_when_records_stop(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1003, lat=LAT + 10 * STEP))
        self.assertEqual(
            self.tracker.update(None, T0 + timedelta(minutes=20)), vs.STATE_STALE
        )

    def test_standing_without_history_is_stationary_then_parked(self):
        feed(self.tracker, record(0))
        self.assertEqual(feed(self.tracker, record(3)), vs.STATE_STATIONARY)
        self.assertEqual(feed(self.tracker, record(6)), vs.STATE_STATIONARY)
        self.assertEqual(feed(self.tracker, record(9)), vs.STATE_STATIONARY)
        self.assertEqual(feed(self.tracker, record(12)), vs.STATE_PARKED)

    def test_trip_with_temporary_stop_and_end(self):
        feed(self.tracker, record(0, odometer=1000))
        self.assertEqual(
            feed(self.tracker, record(3, odometer=1002, lat=LAT + 10 * STEP)),
            vs.STATE_MOVING,
        )
        self.assertTrue(self.tracker.trip_active)
        self.assertIsNotNone(self.tracker.last_interval.average_speed_kmh)
        # Standing still for one full interval: temporary stop, trip still active.
        self.assertEqual(
            feed(self.tracker, record(6, odometer=1002, lat=LAT + 10 * STEP)),
            vs.STATE_TEMPORARY_STOP,
        )
        self.assertEqual(self.tracker.last_interval.average_speed_kmh, 0.0)
        # Moving again.
        self.assertEqual(
            feed(self.tracker, record(9, odometer=1004, lat=LAT + 20 * STEP)),
            vs.STATE_MOVING,
        )
        self.assertEqual(self.tracker.attributes()["trip_distance_km"], 4)
        # Standing until the trip end timeout passes.
        lat = LAT + 20 * STEP
        for minute in (12, 15, 18):
            self.assertEqual(
                feed(self.tracker, record(minute, odometer=1004, lat=lat)),
                vs.STATE_TEMPORARY_STOP,
            )
        self.assertEqual(
            feed(self.tracker, record(21, odometer=1004, lat=lat)), vs.STATE_PARKED
        )
        self.assertFalse(self.tracker.trip_active)

    def test_plugging_in_ends_trip(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1003, lat=LAT + 10 * STEP))
        self.assertEqual(
            feed(self.tracker, record(6, odometer=1003, lat=LAT + 10 * STEP, plugged=True)),
            vs.STATE_PARKED,
        )
        self.assertFalse(self.tracker.trip_active)

    def test_gps_jitter_is_not_movement(self):
        feed(self.tracker, record(0))
        feed(self.tracker, record(3, lat=LAT + 0.0003))  # about 33 m
        self.assertFalse(self.tracker.moving)

    def test_slow_traffic_detected_by_position_without_odometer_change(self):
        feed(self.tracker, record(0, odometer=1000))
        state = feed(self.tracker, record(3, odometer=1000, lat=LAT + 2 * STEP))
        self.assertEqual(state, vs.STATE_MOVING)

    def test_duplicate_record_does_not_change_verdict(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1002, lat=LAT + 10 * STEP))
        again = record(3, odometer=1002, lat=LAT + 10 * STEP)
        self.assertEqual(feed(self.tracker, again, minutes_after_record=1), vs.STATE_MOVING)
        self.assertFalse(self.tracker.new_record)

    def test_older_record_is_ignored(self):
        feed(self.tracker, record(3, odometer=1002))
        feed(self.tracker, record(0, odometer=1000))
        self.assertEqual(self.tracker.snapshot.odometer, 1002)

    def test_missing_odometer_and_position_gives_unknown_movement(self):
        feed(self.tracker, record(0, odometer=None, lat=None, lon=None))
        state = feed(self.tracker, record(3, odometer=None, lat=None, lon=None))
        self.assertIsNone(self.tracker.moving)
        self.assertEqual(state, vs.STATE_UNDETERMINED)

    def test_single_km_without_gps_is_not_a_trip_start(self):
        # Rolling 50 m across a kilometre mark must not look like 20 km/h.
        feed(self.tracker, record(0, odometer=1000, lat=None, lon=None))
        feed(self.tracker, record(3, odometer=1001, lat=None, lon=None))
        self.assertFalse(self.tracker.moving)

    def test_single_km_with_small_gps_move_is_not_movement(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1001, lat=LAT + 0.00045))  # about 50 m
        self.assertFalse(self.tracker.moving)

    def test_single_km_continues_a_moving_trip_without_gps(self):
        feed(self.tracker, record(0, odometer=1000, lat=None, lon=None))
        feed(self.tracker, record(3, odometer=1002, lat=None, lon=None))
        self.assertTrue(self.tracker.moving)
        feed(self.tracker, record(6, odometer=1003, lat=None, lon=None))
        self.assertTrue(self.tracker.moving)

    def test_two_km_with_frozen_gps_is_movement(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1002))
        self.assertTrue(self.tracker.moving)

    def test_odometer_backwards_is_ignored(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=999))
        self.assertIsNone(self.tracker.last_interval.odometer_delta_km)
        self.assertFalse(self.tracker.moving)  # position known and unchanged

    def test_zero_odometer_reading_is_not_a_trip(self):
        for minute in (0, 3):
            feed(self.tracker, record(minute, odometer=80187))
        feed(self.tracker, record(6, odometer=0))
        feed(self.tracker, record(9, odometer=80187))
        self.assertEqual(self.tracker.trips_ended, 0)
        self.assertIsNone(self.tracker.last_trip)
        self.assertFalse(self.tracker.moving)
        self.assertEqual(self.tracker.snapshot.odometer, 80187)

    def test_low_odometer_glitch_is_not_a_trip(self):
        for minute in (0, 3):
            feed(self.tracker, record(minute, odometer=80187))
        feed(self.tracker, record(6, odometer=80100))
        feed(self.tracker, record(9, odometer=80187))
        self.assertEqual(self.tracker.trips_ended, 0)
        self.assertFalse(self.tracker.moving)

    def test_high_odometer_glitch_is_not_a_trip_and_does_not_stick(self):
        for minute in (0, 3):
            feed(self.tracker, record(minute, odometer=80187))
        feed(self.tracker, record(6, odometer=99999))
        self.assertFalse(self.tracker.moving)
        feed(self.tracker, record(9, odometer=80187))
        self.assertFalse(self.tracker.moving)
        self.assertEqual(self.tracker.trips_ended, 0)
        # Real driving afterwards is still seen.
        feed(self.tracker, record(12, odometer=80190, lat=LAT + 0.03))
        self.assertTrue(self.tracker.moving)

    def test_long_gap_with_real_distance_is_plausible(self):
        feed(self.tracker, record(0, odometer=80187))
        feed(self.tracker, record(120, odometer=80387, lat=LAT + 1))
        self.assertTrue(self.tracker.moving)

    def test_null_false_zero_fields_are_kept_apart(self):
        feed(self.tracker, record(0, odometer=0, plugged=None))
        self.assertIsNone(self.tracker.snapshot.odometer)  # 0 km is no reading
        self.assertIsNone(self.tracker.snapshot.plugged)
        feed(self.tracker, record(3, odometer=0, plugged=False))
        self.assertIs(self.tracker.snapshot.plugged, False)

    def test_record_without_timestamp_is_unknown(self):
        data = record(0)
        del data["timestamp"]
        del data["lastUpdate"]
        self.assertIsNone(self.tracker.update(data, T0))


class TestVwPositionSignal(unittest.TestCase):
    """Replays the VW ID.4 drive of 2026-12-08 (odometer and position presence
    from the diagnostic log; coordinates are synthetic)."""

    DRIVE = [
        # minute, odometer, position present, plugged, expected state
        (0, 80151, True, True, vs.STATE_PARKED),
        (3, 80151, True, True, vs.STATE_PARKED),
        (12, 80151, False, False, None),  # unplugged, car woken: not learned yet
        (15, 80151, False, False, None),
        (18, 80154, False, False, vs.STATE_MOVING),  # learns: driving without position
        (21, 80155, False, False, vs.STATE_MOVING),
        (24, 80155, True, False, vs.STATE_PARKED),  # stop with the car switched off
        (27, 80155, False, False, vs.STATE_READY),  # switched on, not moving yet
        (30, 80157, False, False, vs.STATE_MOVING),
        (33, 80159, True, False, vs.STATE_PARKED),  # arrived and switched off
        (36, 80159, True, False, vs.STATE_PARKED),
    ]

    def setUp(self):
        self.tracker = vs.VehicleStateTracker()

    def test_replay_drive(self):
        for minute, odometer, has_pos, plugged, expected in self.DRIVE:
            data = record(
                minute,
                odometer=odometer,
                lat=LAT if has_pos else None,
                lon=LON if has_pos else None,
                plugged=plugged,
            )
            state = feed(self.tracker, data)
            if expected is not None:
                self.assertEqual(state, expected, f"minute {minute}")
        self.assertTrue(self.tracker.position_hides_when_on)
        self.assertFalse(self.tracker.trip_active)
        self.assertFalse(self.tracker.moving)

    def test_after_learning_unplug_and_wake_is_ready(self):
        self.test_replay_drive()
        state = feed(self.tracker, record(60, odometer=80159, lat=None, lon=None))
        self.assertEqual(state, vs.STATE_READY)
        self.assertTrue(self.tracker.vehicle_on)

    def test_on_too_long_without_movement_falls_back(self):
        self.test_replay_drive()
        for minute in range(60, 60 + 130, 3):
            state = feed(self.tracker, record(minute, odometer=80159, lat=None, lon=None))
        self.assertEqual(state, vs.STATE_PARKED)

    def test_missing_position_alone_does_not_learn(self):
        # Position never seen (no location scope): no on/off signal is learned.
        feed(self.tracker, record(0, odometer=1000, lat=None, lon=None))
        feed(self.tracker, record(3, odometer=1003, lat=None, lon=None))
        self.assertFalse(self.tracker.position_hides_when_on)
        self.assertIsNone(self.tracker.vehicle_on)

    def test_learned_flag_restored(self):
        feed(self.tracker, record(0, lat=None, lon=None))
        self.tracker.restore({"position_hides_when_on": True})
        self.assertTrue(self.tracker.position_hides_when_on)
        self.assertEqual(self.tracker.state, vs.STATE_READY)


class TestRestore(unittest.TestCase):
    def setUp(self):
        self.tracker = vs.VehicleStateTracker(
            vs.TrackerConfig(move_threshold_m=150, trip_end_timeout=600, stale_after=900)
        )

    def saved(self, last_movement_min, trip_start_min=-20):
        return {
            "last_movement": (T0 + timedelta(minutes=last_movement_min)).isoformat(),
            "trip_start": (T0 + timedelta(minutes=trip_start_min)).isoformat(),
            "trip_start_odometer_km": 990,
        }

    def test_restart_during_stop_resumes_trip(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1000))
        self.assertEqual(self.tracker.state, vs.STATE_STATIONARY)
        self.assertTrue(self.tracker.restore(self.saved(-2)))
        self.assertEqual(self.tracker.state, vs.STATE_TEMPORARY_STOP)
        self.assertEqual(self.tracker.attributes()["trip_distance_km"], 10)

    def test_old_trip_is_not_resumed(self):
        feed(self.tracker, record(0))
        feed(self.tracker, record(3))
        self.assertFalse(self.tracker.restore(self.saved(-30)))
        self.assertFalse(self.tracker.trip_active)

    def test_restore_ignored_after_movement_seen(self):
        feed(self.tracker, record(0, odometer=1000))
        feed(self.tracker, record(3, odometer=1003, lat=LAT + 10 * STEP))
        self.assertFalse(self.tracker.restore(self.saved(-2)))

    def test_restore_ignores_junk(self):
        feed(self.tracker, record(0))
        self.assertFalse(self.tracker.restore(None))
        self.assertFalse(self.tracker.restore({"last_movement": "x", "trip_start": None}))


class TestPolling(unittest.TestCase):
    def setUp(self):
        self.tracker = vs.VehicleStateTracker()
        for minute in (0, 3, 6):
            feed(self.tracker, record(minute))

    def test_cadence_estimate(self):
        self.assertEqual(self.tracker.cadence, 180)

    def test_no_cadence_uses_base_interval(self):
        fresh = vs.VehicleStateTracker()
        feed(fresh, record(0))
        self.assertEqual(fresh.next_poll_delay(T0, 60), 60)

    def test_publish_lag_learned(self):
        # Each record was first seen 30 s after its timestamp; half a retry is taken off.
        self.assertEqual(self.tracker.publish_lag, 15)

    def test_poll_skips_until_next_record_is_served(self):
        last = T0 + timedelta(minutes=6)
        # Record seen 30 s after its timestamp: the next one is served at 180 + 15 s.
        self.assertEqual(
            self.tracker.next_poll_delay(last + timedelta(seconds=30), 60), 165
        )
        # Record due in 55 s, but never sooner than the interval the user set.
        self.assertEqual(
            self.tracker.next_poll_delay(last + timedelta(seconds=140), 60), 60
        )

    def test_short_interval_never_more_requests_than_fixed(self):
        last = T0 + timedelta(minutes=6)
        now = last + timedelta(seconds=30)
        polls, t = 0, now
        # Simulate one cadence: count polls until the next record is due.
        while (t - last).total_seconds() < 180 + 15:
            t += timedelta(seconds=self.tracker.next_poll_delay(t, 60))
            polls += 1
        self.assertLessEqual(polls, 3)

    def test_overdue_record_retried_at_user_interval(self):
        last = T0 + timedelta(minutes=6)
        self.assertEqual(
            self.tracker.next_poll_delay(last + timedelta(seconds=200), 60), 60
        )
        self.assertEqual(
            self.tracker.next_poll_delay(last + timedelta(seconds=800), 60), 60
        )

    def test_long_user_interval_is_respected(self):
        last = T0 + timedelta(minutes=6)
        for offset in (5, 60, 175, 200):
            delay = self.tracker.next_poll_delay(last + timedelta(seconds=offset), 3600)
            self.assertGreaterEqual(delay, 3600)
            self.assertLessEqual(delay, 3600 + 180)

    def test_long_interval_lands_after_a_record(self):
        last = T0 + timedelta(minutes=6)
        now = last + timedelta(seconds=5)
        delay = self.tracker.next_poll_delay(now, 600)
        since_record = (now + timedelta(seconds=delay) - last).total_seconds() % 180
        self.assertAlmostEqual(since_record, self.tracker.publish_lag, delta=1)

    def test_never_faster_than_user_interval(self):
        last = T0 + timedelta(minutes=6)
        for offset in range(0, 1200, 5):
            delay = self.tracker.next_poll_delay(last + timedelta(seconds=offset), 60)
            self.assertGreaterEqual(delay, 60, offset)

    def test_late_records_never_more_requests_than_fixed(self):
        # Records stop after the last one: count polls over 20 minutes.
        last = T0 + timedelta(minutes=6)
        t, polls = last + timedelta(seconds=30), 0
        while (t - last).total_seconds() < 1230:
            t += timedelta(seconds=self.tracker.next_poll_delay(t, 60))
            polls += 1
        self.assertLessEqual(polls, 20)


if __name__ == "__main__":
    unittest.main()


class TestTripSummary(unittest.TestCase):
    """Trips from the real VW ID.4 records of 2026-12-08 (odometer, level, range,
    position presence and plugged from the diagnostic log; coordinates synthetic)."""

    START = datetime(2026, 12, 8, 5, 30, 25, tzinfo=timezone.utc)
    RECORDS = [
        # time (UTC), odometer, level, range, position present, plugged
        ("05:30:25", 80151, 80, 289, True, True),
        ("05:33:26", 80151, 80, 289, True, True),
        ("06:03:32", 80151, 80, 285, True, True),
        ("06:06:31", 80151, 80, 281, False, False),
        ("06:09:30", 80151, 78, 279, False, False),
        ("06:12:29", 80154, 78, 274, False, False),
        ("06:15:30", 80155, 77, 273, False, False),
        ("06:18:30", 80155, 77, 269, True, False),
        ("06:21:29", 80155, 77, 273, False, False),
        ("06:24:29", 80157, 76, 269, False, False),
        ("06:27:30", 80159, 75, 262, True, False),
        ("06:30:30", 80159, 75, 262, True, False),
        ("06:48:30", 80159, 75, 262, True, False),
        ("06:51:30", 80159, 75, 275, False, False),
        ("06:54:30", 80161, 75, 270, False, False),
        ("06:57:29", 80162, 74, 269, False, False),
        ("07:00:29", 80163, 74, 269, False, False),
        ("07:03:26", 80164, 74, 255, False, False),
        ("07:06:30", 80165, 73, 254, False, False),
        ("07:09:31", 80167, 72, 252, False, False),
        ("07:12:31", 80169, 72, 252, False, False),
        ("07:15:30", 80171, 71, 248, False, False),
        ("07:18:27", 80172, 71, 248, False, False),
        ("07:21:26", 80174, 71, 248, False, False),
        ("07:24:31", 80176, 70, 246, False, False),
        ("07:27:31", 80177, 70, 246, False, False),
    ]

    @staticmethod
    def at(clock):
        h, m, s = (int(x) for x in clock.split(":"))
        return datetime(2026, 12, 8, h, m, s, tzinfo=timezone.utc)

    def make(self, clock, odometer, level, range_km, has_pos, plugged):
        when = self.at(clock)
        return {
            "odometer": odometer,
            "range": range_km,
            "level": level,
            "charging": "Disconnected",
            "plugged": plugged,
            "latitude": LAT if has_pos else None,
            "longitude": LON if has_pos else None,
            "status": None,
            "timestamp": ms(when),
            "lastUpdate": ms(when),
        }

    def replay(self, tracker, records):
        ended = []
        for row in records:
            before = tracker.trips_ended
            when = self.at(row[0])
            tracker.update(self.make(*row), when + timedelta(seconds=80))
            if tracker.trips_ended != before:
                ended.append(dict(tracker.last_trip))
        return ended

    def test_morning_trips(self):
        tracker = vs.VehicleStateTracker()
        ended = self.replay(tracker, self.RECORDS)
        self.assertEqual(len(ended), 2)
        first, second = ended
        # Switched off at 06:18 (position back): first trip ends.
        self.assertEqual(first["start"], self.at("06:09:30").isoformat())
        self.assertEqual(first["end"], self.at("06:15:30").isoformat())
        self.assertEqual(first["distance_km"], 4)
        self.assertEqual(first["level_used_percent"], 1)
        self.assertEqual(first["range_used_km"], 10)
        self.assertEqual(first["stops"], 0)
        self.assertEqual(first["driving_minutes"], 6.0)
        self.assertAlmostEqual(first["average_speed_kmh"], 40.0, delta=0.5)
        # Started again at 06:21, back parked in the 06:27 record.
        self.assertEqual(second["start"], self.at("06:21:29").isoformat())
        self.assertEqual(second["end"], self.at("06:27:30").isoformat())
        self.assertEqual(second["distance_km"], 4)
        self.assertEqual(second["start_level_percent"], 77)
        self.assertEqual(second["end_level_percent"], 75)
        self.assertEqual(second["level_per_100km_percent"], 50.0)
        # The third trip is still running at 07:27.
        self.assertTrue(tracker.trip_active)
        self.assertEqual(tracker.trip_start_time, self.at("06:51:30"))
        self.assertEqual(tracker.trip_start_level, 75)
        self.assertEqual(tracker.state, vs.STATE_MOVING)

    def test_third_trip_ends_when_parked(self):
        tracker = vs.VehicleStateTracker()
        self.replay(tracker, self.RECORDS)
        ended = self.replay(tracker, [
            ("07:30:31", 80178, 70, 245, False, False),
            ("07:33:30", 80178, 70, 245, True, False),
        ])
        self.assertEqual(len(ended), 1)
        trip = ended[0]
        self.assertEqual(trip["distance_km"], 19)
        self.assertEqual(trip["start_odometer_km"], 80159)
        self.assertEqual(trip["end_odometer_km"], 80178)
        # +1 km while already moving still counts: the last movement is 07:30.
        self.assertEqual(trip["end"], self.at("07:30:31").isoformat())
        self.assertEqual(trip["level_used_percent"], 5)
        self.assertEqual(trip["duration_minutes"], 39.0)
        self.assertEqual(trip["stops"], 0)
        self.assertEqual(tracker.state, vs.STATE_PARKED)
        self.assertFalse(tracker.trip_active)

    def test_stop_counted_when_trip_goes_on(self):
        tracker = vs.VehicleStateTracker()
        rows = [
            ("08:00:00", 1000, 60, 200, True, False),
            ("08:03:00", 1000, 60, 200, False, False),
            ("08:06:00", 1003, 59, 196, False, False),  # learns, trip starts 08:03
            ("08:09:00", 1003, 59, 196, False, False),  # red light, still on
            ("08:12:00", 1006, 58, 192, False, False),  # goes on: one stop
            ("08:15:00", 1006, 58, 192, True, False),   # parked
        ]
        ended = self.replay(tracker, rows)
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["stops"], 1)
        self.assertEqual(ended[0]["distance_km"], 6)
        self.assertEqual(ended[0]["duration_minutes"], 9.0)
        self.assertEqual(ended[0]["driving_minutes"], 6.0)
        self.assertEqual(ended[0]["average_speed_kmh"], 60.0)

    def test_trip_ends_by_timeout_without_position_signal(self):
        tracker = vs.VehicleStateTracker()
        rows = [("09:00:00", 500, 50, 150, False, False),
                ("09:03:00", 503, 49, 146, False, False),
                ("09:06:00", 505, 48, 143, False, False)]
        rows += [(f"09:{m:02d}:00", 505, 48, 143, False, False) for m in range(9, 25, 3)]
        ended = self.replay(tracker, rows)
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["end"], self.at("09:06:00").isoformat())
        self.assertEqual(ended[0]["distance_km"], 5)

    def test_plugged_after_trip_ends_it(self):
        tracker = vs.VehicleStateTracker()
        rows = [("10:00:00", 700, 40, 120, False, False),
                ("10:03:00", 703, 39, 116, False, False),
                ("10:06:00", 703, 39, 116, False, True)]
        ended = self.replay(tracker, rows)
        self.assertEqual(len(ended), 1)
        self.assertEqual(tracker.state, vs.STATE_PARKED)

    def test_no_trip_without_movement(self):
        tracker = vs.VehicleStateTracker()
        ended = self.replay(tracker, self.RECORDS[:5])
        self.assertEqual(ended, [])
        self.assertIsNone(tracker.last_trip)

    def test_open_trip_details_survive_restart(self):
        tracker = vs.VehicleStateTracker()
        self.replay(tracker, self.RECORDS)
        saved = tracker.attributes()
        fresh = vs.VehicleStateTracker()
        fresh.update(self.make("07:30:31", 80178, 70, 245, False, False),
                     self.at("07:30:31") + timedelta(seconds=80))
        fresh.restore(saved)
        self.assertTrue(fresh.trip_active)
        self.assertEqual(fresh.trip_start_level, 75)
        self.assertEqual(fresh.trip_start_odometer, 80159)
        self.assertGreater(fresh.trip_driving_seconds, 0)
        ended = self.replay(fresh, [("07:33:30", 80178, 70, 245, True, False)])
        self.assertEqual(ended[0]["distance_km"], 19)
        self.assertEqual(ended[0]["start"], self.at("06:51:30").isoformat())

    def test_last_trip_restore(self):
        tracker = vs.VehicleStateTracker()
        ended = self.replay(tracker, self.RECORDS[:11])
        fresh = vs.VehicleStateTracker()
        self.assertTrue(fresh.restore_last_trip(ended[-1]))
        self.assertEqual(fresh.last_trip["distance_km"], 4)
        self.assertEqual(fresh.trips_ended, 0)  # restored, not a new trip: no event
        self.assertFalse(fresh.restore_last_trip(ended[0]))  # only once
        self.assertFalse(vs.VehicleStateTracker().restore_last_trip({"distance_km": 3}))

    def test_short_trip_with_single_kilometres_while_on(self):
        # Real records 07:48-08:00: switched on, +1 km, +1 km and parked again.
        tracker = vs.VehicleStateTracker()
        self.replay(tracker, self.RECORDS)
        ended = self.replay(tracker, [
            ("07:30:25", 80179, 69, 245, False, False),
            ("07:33:25", 80181, 69, 245, False, False),
            ("07:36:29", 80182, 68, 245, False, False),
            ("07:39:30", 80183, 68, 245, False, False),
            ("07:42:32", 80183, 68, 245, False, False),
            ("07:45:26", 80185, 67, 245, False, False),
            ("07:48:26", 80185, 67, 245, True, False),
        ])
        self.assertEqual(len(ended), 1)
        self.assertEqual(ended[0]["distance_km"], 26)
        self.assertEqual(ended[0]["stops"], 1)
        states = []
        ended = []
        for row in [
            ("07:51:26", 80185, 67, 245, True, False),
            ("07:54:26", 80185, 67, 245, False, False),
            ("07:57:25", 80186, 67, 245, False, False),
            ("08:00:32", 80187, 66, 244, True, False),
        ]:
            ended += self.replay(tracker, [row])
            states.append(tracker.state)
        self.assertEqual(states, [vs.STATE_PARKED, vs.STATE_READY, vs.STATE_MOVING, vs.STATE_PARKED])
        self.assertEqual(len(ended), 1)
        trip = ended[0]
        self.assertEqual(trip["start"], self.at("07:54:26").isoformat())
        self.assertEqual(trip["end"], self.at("08:00:32").isoformat())
        self.assertEqual(trip["distance_km"], 2)
        self.assertEqual(trip["level_used_percent"], 1)

    def test_single_kilometre_while_parked_is_not_a_trip(self):
        # Position present on both records (car off): +1 stays a rounding artefact.
        tracker = vs.VehicleStateTracker()
        self.replay(tracker, self.RECORDS[:11])
        before = tracker.trips_ended
        self.replay(tracker, [("06:30:30", 80160, 75, 262, True, False)])
        self.assertEqual(tracker.trips_ended, before)
        self.assertEqual(tracker.state, vs.STATE_PARKED)


class TestEveningTrips(unittest.TestCase):
    """Real records of the evening of 2026-12-08, recorded live by the deployed
    integration: 6 km, ten minutes parked, then 24 km with one stop."""

    at = staticmethod(TestTripSummary.at)
    make = TestTripSummary.make
    replay = TestTripSummary.replay

    EVENING = [
        # time (UTC), odometer, level, range, position present, plugged
        ("17:36:32", 80187, 66, 219, True, False),
        ("17:39:33", 80187, 66, 219, True, False),
        ("17:42:26", 80187, 64, 219, False, False),
        ("17:45:31", 80189, 63, 218, False, False),
        ("17:48:46", 80190, 62, 214, False, False),
        ("17:51:26", 80192, 62, 209, False, False),
        ("17:54:26", 80193, 61, 208, False, False),
        ("17:57:24", 80193, 61, 205, True, False),
        ("18:00:34", 80193, 61, 205, True, False),
        ("18:03:31", 80193, 61, 205, True, False),
        ("18:06:27", 80193, 61, 205, True, False),
        ("18:09:29", 80193, 61, 205, True, False),
        ("18:12:32", 80193, 61, 205, True, False),
        ("18:15:29", 80194, 61, 207, False, False),
        ("18:18:27", 80195, 61, 207, False, False),
        ("18:21:30", 80198, 59, 203, False, False),
        ("18:24:30", 80200, 58, 198, False, False),
        ("18:27:27", 80203, 57, 191, False, False),
        ("18:30:26", 80204, 57, 191, False, False),
        ("18:33:26", 80206, 56, 187, False, False),
        ("18:36:25", 80208, 56, 187, False, False),
        ("18:39:26", 80211, 55, 185, False, False),
        ("18:42:30", 80213, 54, 180, False, False),
        ("18:45:25", 80214, 54, 180, False, False),
        ("18:48:30", 80217, 53, 177, False, False),
        ("18:51:30", 80217, 53, 173, False, False),
        ("18:54:30", 80218, 53, 170, True, False),
        ("18:57:26", 80218, 53, 170, True, False),
    ]

    def replay_states(self, tracker, records):
        ended, states = [], []
        for row in records:
            ended += self.replay(tracker, [row])
            states.append(tracker.state)
        return ended, states

    def check_evening(self, tracker, check_states=True):
        ended, states = self.replay_states(tracker, self.EVENING)
        self.assertEqual(len(ended), 2)
        first, second = ended
        self.assertEqual(first["start"], self.at("17:42:26").isoformat())
        self.assertEqual(first["end"], self.at("17:54:26").isoformat())
        self.assertEqual(first["distance_km"], 6)
        self.assertEqual(first["duration_minutes"], 12.0)
        self.assertEqual(first["driving_minutes"], 12.0)
        self.assertEqual(first["stops"], 0)
        self.assertEqual(first["average_speed_kmh"], 30.0)
        self.assertEqual(first["level_used_percent"], 3)
        self.assertEqual(first["range_used_km"], 14)
        # +1 km while parked-to-on at 18:15 is not yet movement: the trip
        # starts there because the next interval moves.
        self.assertEqual(second["start"], self.at("18:15:29").isoformat())
        self.assertEqual(second["end"], self.at("18:54:30").isoformat())
        self.assertEqual(second["distance_km"], 24)
        self.assertEqual(second["start_odometer_km"], 80194)
        self.assertEqual(second["end_odometer_km"], 80218)
        self.assertEqual(second["duration_minutes"], 39.0)
        self.assertEqual(second["driving_minutes"], 36.0)
        self.assertEqual(second["stops"], 1)  # 18:48-18:51, then +1 km into the spot
        self.assertEqual(second["average_speed_kmh"], 40.0)
        self.assertEqual(second["level_used_percent"], 8)
        self.assertEqual(second["level_per_100km_percent"], 33.3)
        self.assertEqual(second["range_used_km"], 37)
        self.assertFalse(tracker.trip_active)
        if not check_states:
            return
        self.assertEqual(states[1], vs.STATE_PARKED)       # 17:39
        self.assertEqual(states[6], vs.STATE_MOVING)       # 17:54
        self.assertEqual(states[7], vs.STATE_PARKED)       # 17:57
        self.assertEqual(states[13], vs.STATE_READY)       # 18:15
        self.assertEqual(states[14], vs.STATE_MOVING)      # 18:18
        self.assertEqual(states[25], vs.STATE_TEMPORARY_STOP)  # 18:51
        self.assertEqual(states[26], vs.STATE_PARKED)      # 18:54
        self.assertFalse(tracker.trip_active)

    def test_evening_trips_after_learned_signal(self):
        # As deployed: the VW position signal was learned in the morning.
        tracker = vs.VehicleStateTracker()
        tracker.position_hides_when_on = True
        self.check_evening(tracker)

    def test_evening_trips_from_scratch(self):
        # Fresh install: the signal is learned during the first trip, the
        # trips come out the same (states before that are only stationary).
        tracker = vs.VehicleStateTracker()
        self.check_evening(tracker, check_states=False)
        self.assertTrue(tracker.position_hides_when_on)
