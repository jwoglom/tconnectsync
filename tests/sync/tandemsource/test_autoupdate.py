#!/usr/bin/env python3
"""
Regression tests for negative-sleep crash in TandemSourceAutoupdate.

When the pump's reported maxDateWithEvents is interpreted as being in the
future (e.g. timezone mismatch where arrow tags a local-time string as UTC),
`now - last_max_date_with_events` produced a negative value that landed in
the rolling-average list, which in turn fed `time.sleep()` and crashed the
process with `ValueError: sleep length must be non-negative`.
"""

import unittest
from unittest import mock
from unittest.mock import patch

import arrow
import requests

from tconnectsync.api.common import ApiException, ApiLoginException
from tconnectsync.sync.tandemsource.autoupdate import TandemSourceAutoupdate

from ...secrets import build_secrets


class _FakeTConnect:
    pass


class _FakeNightscout:
    pass


class TestAutoupdateNegativeSleep(unittest.TestCase):
    def setUp(self):
        self.secret = build_secrets(
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=1,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )

    def _run_one_iteration(self, autoupdate, future_offset_seconds=None, max_date_iso=None):
        """Drive one autoupdate loop iteration. Either pass `future_offset_seconds`
        (produces a UTC-tagged ISO string `future_offset_seconds` ahead of now) or
        pass `max_date_iso` directly (used by tests that need a specific format,
        e.g. naive local-time strings to exercise the TIMEZONE_NAME parsing fix)."""
        if max_date_iso is None:
            assert future_offset_seconds is not None
            max_date_iso = arrow.utcnow().shift(seconds=future_offset_seconds).isoformat()
        future_iso = max_date_iso

        sleep_calls = []

        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.return_value = {
                "assignmentId": "test-device-1",
                "maxDateOfEvents": future_iso,
            }
            mock_process.return_value.process.return_value = (1, 999)

            autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)

        return sleep_calls

    def test_time_sleep_never_called_with_negative_value(self):
        """Defensive clamp: even with negative rolling-avg entries, time.sleep
        must receive a non-negative argument."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        # Simulate state after prior iterations where pump timestamps were
        # consistently ~2h in the future (TZ skew).
        autoupdate.time_diffs_between_updates = [-7200.0, -7200.0, -7200.0]
        autoupdate.last_max_date_with_events = (
            arrow.utcnow().float_timestamp + 7200
        )
        autoupdate.last_event_seqnum = 12345

        sleep_calls = self._run_one_iteration(autoupdate, future_offset_seconds=7260)

        self.assertTrue(sleep_calls, "Expected at least one time.sleep call")
        for call_arg in sleep_calls:
            self.assertGreaterEqual(
                call_arg, 0,
                "time.sleep was called with negative value %r" % call_arg,
            )

    def test_negative_diff_not_recorded_in_rolling_average(self):
        """Root cause: a negative `now - last_max_date_with_events` indicates
        clock skew and must not be appended to the rolling-average list."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        # Previous max-date is 2h in the future, so `now - past_future = negative`.
        autoupdate.last_max_date_with_events = (
            arrow.utcnow().float_timestamp + 7200
        )
        autoupdate.last_event_seqnum = 12345

        self._run_one_iteration(autoupdate, future_offset_seconds=7260)

        for diff in autoupdate.time_diffs_between_updates:
            self.assertGreaterEqual(
                diff, 0,
                "Negative diff %r leaked into time_diffs_between_updates" % diff,
            )

    def test_positive_diff_is_still_recorded(self):
        """Sanity check: the happy path (pump timestamp in the past) still
        feeds the rolling average."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        # Previous max-date is 5min in the PAST — normal case.
        autoupdate.last_max_date_with_events = (
            arrow.utcnow().float_timestamp - 300
        )
        autoupdate.last_event_seqnum = 12345

        self._run_one_iteration(autoupdate, future_offset_seconds=60)

        self.assertEqual(
            len(autoupdate.time_diffs_between_updates), 1,
            "Expected exactly one positive diff to be recorded",
        )
        self.assertGreater(autoupdate.time_diffs_between_updates[0], 0)


class TestAutoupdateNaiveTimestampParsing(unittest.TestCase):
    """Root cause regression: Tandem Source EU returns maxDateOfEvents as a
    naive ISO string in the pump's local timezone (no offset marker). Before
    the fix, arrow.get() defaulted naive strings to UTC, shifting the timestamp
    into the future of `now` by the local UTC offset and producing chronic
    negative time diffs (every cycle in production logs from 2026-05-19/20).

    Parsing now routes through the API layer's naive_local_to_utc(), which
    applies tzinfo=TIMEZONE_NAME only when the string carries no offset marker.
    Strings with an embedded offset (Z, +HH, +HHMM, +HH:MM) are honored as-is.

    Note that naive_local_to_utc() reads the module-level TIMEZONE_NAME rather
    than the secret object passed to TandemSourceAutoupdate, so these tests
    patch the constant where the function looks it up. Both resolve to the same
    env var in production."""

    def test_naive_local_time_string_parsed_in_configured_tz(self):
        secret = build_secrets(
            TIMEZONE_NAME="Europe/Berlin",
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=1,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )
        autoupdate = TandemSourceAutoupdate(secret)

        # Simulate the production scenario: pump reports its local wall-clock
        # time as a naive ISO string with no offset marker.
        now_berlin = arrow.now("Europe/Berlin")
        naive_local_iso = now_berlin.format("YYYY-MM-DDTHH:mm:ss")
        self.assertNotIn("+", naive_local_iso, "fixture must be naive (no TZ)")
        self.assertNotIn("Z", naive_local_iso, "fixture must be naive (no TZ)")

        sleep_calls = []
        with patch(
            "tconnectsync.api.tandemsource.TIMEZONE_NAME", "Europe/Berlin"
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.return_value = {
                "assignmentId": "test-device-1",
                "maxDateOfEvents": naive_local_iso,
            }
            mock_process.return_value.process.return_value = (1, 999)

            autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)

        # After the fix, the parsed epoch should match wall-clock now (give or
        # take a second for test execution), NOT now + UTC_offset.
        recorded_epoch = autoupdate.last_max_date_with_events
        wall_clock_epoch = arrow.utcnow().float_timestamp
        delta = abs(recorded_epoch - wall_clock_epoch)
        self.assertLess(
            delta, 10,
            "Naive local-time string was misinterpreted as UTC (delta=%0.1fs). "
            "Expected parser to honor TIMEZONE_NAME=Europe/Berlin." % delta,
        )

    def test_embedded_tz_marker_still_honored(self):
        """A maxDateWithEvents that DOES carry an offset (e.g. US fixtures,
        future format changes) must still parse correctly even with a
        mismatching TIMEZONE_NAME, because the helper short-circuits to
        plain arrow.get() when an offset is present."""
        secret = build_secrets(
            TIMEZONE_NAME="Europe/Berlin",  # deliberately wrong for the fixture
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=1,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )
        autoupdate = TandemSourceAutoupdate(secret)

        # Pump in US Eastern reports with explicit -05:00 / -04:00 offset,
        # like the existing test_process.py fixture.
        now_eastern = arrow.now("America/New_York")
        tz_tagged_iso = now_eastern.isoformat()
        self.assertIn(
            ":", tz_tagged_iso[-6:],
            "fixture must include an explicit TZ offset",
        )

        sleep_calls = []
        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.return_value = {
                "assignmentId": "test-device-1",
                "maxDateOfEvents": tz_tagged_iso,
            }
            mock_process.return_value.process.return_value = (1, 999)

            autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)

        recorded_epoch = autoupdate.last_max_date_with_events
        wall_clock_epoch = arrow.utcnow().float_timestamp
        delta = abs(recorded_epoch - wall_clock_epoch)
        self.assertLess(
            delta, 10,
            "Embedded TZ offset was overridden by TIMEZONE_NAME (delta=%0.1fs). "
            "Helper should short-circuit to arrow.get() when offset present." % delta,
        )


class TestAutoupdateTransientNetworkError(unittest.TestCase):
    """Regression: DNS failures and connection resets used to propagate up
    from ChooseDevice / ProcessTimeRange and exit the process, leading
    Docker/Synology to restart the container hourly and email the user.

    The fix wraps the loop body in a try/except for requests' ConnectionError,
    Timeout, ChunkedEncodingError, and RetryError; logs a warning; sleeps;
    and continues. Sustained outages still trigger the NO_DATA_FAILURE_MINUTES
    safety net (covered by other paths).

    Network errors share the incremental backoff of TestAutoupdateApiErrorBackoff
    (30s, doubling, capped at DEFAULT_SLEEP_SECONDS) rather than the flat
    DEFAULT_SLEEP_SECONDS they originally used: a 2-second DNS blip should not
    cost a 5-minute sync gap, while a real outage still settles at 5 minutes."""

    def setUp(self):
        self.secret = build_secrets(
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=2,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )

    def _drive(self, autoupdate, choose_side_effect):
        """Drive autoupdate.process() with patched ChooseDevice and ProcessTimeRange.
        Returns (sleep_calls, result)."""
        sleep_calls = []
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.side_effect = choose_side_effect
            mock_process.return_value.process.return_value = (1, 999)
            result = autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)
        return sleep_calls, result, future_iso

    def test_connection_error_does_not_crash_loop(self):
        """A DNS failure on the first iteration must not exit the process;
        the loop should sleep and try again."""
        autoupdate = TandemSourceAutoupdate(self.secret)

        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        sleep_calls, result, _ = self._drive(
            autoupdate,
            choose_side_effect=[
                requests.exceptions.ConnectionError(
                    "HTTPSConnectionPool(host='source.eu.tandemdiabetes.com', port=443): "
                    "Max retries exceeded with url: /api/... "
                    "(Caused by NameResolutionError(...Temporary failure in name resolution))"
                ),
                {"assignmentId": "test-device-1", "maxDateOfEvents": future_iso},
            ],
        )

        self.assertIn(result, (0, None))
        self.assertEqual(autoupdate.autoupdate_invocations, 2)
        self.assertGreaterEqual(len(sleep_calls), 2)
        self.assertEqual(
            sleep_calls[0], 30,
            "First retry after a network blip should be the short backoff, "
            "not a flat 5-minute wait",
        )

    def test_timeout_does_not_crash_loop(self):
        autoupdate = TandemSourceAutoupdate(self.secret)
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        sleep_calls, _, _ = self._drive(
            autoupdate,
            choose_side_effect=[
                requests.exceptions.Timeout("Read timed out"),
                {"assignmentId": "x", "maxDateOfEvents": future_iso},
            ],
        )
        self.assertEqual(autoupdate.autoupdate_invocations, 2)
        self.assertGreaterEqual(len(sleep_calls), 2)

    def test_chunked_encoding_error_does_not_crash_loop(self):
        """A mid-stream disconnect during pump_events download surfaces as
        ChunkedEncodingError (subclass of RequestException, NOT ConnectionError),
        so it must be in the catch tuple explicitly."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        _, _, _ = self._drive(
            autoupdate,
            choose_side_effect=[
                requests.exceptions.ChunkedEncodingError("Connection broken"),
                {"assignmentId": "x", "maxDateOfEvents": future_iso},
            ],
        )
        self.assertEqual(autoupdate.autoupdate_invocations, 2)

    def test_retry_error_does_not_crash_loop(self):
        """urllib3 retry-budget exhaustion bubbles up as requests.RetryError,
        which is RequestException but not ConnectionError."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        _, _, _ = self._drive(
            autoupdate,
            choose_side_effect=[
                requests.exceptions.RetryError("Max retries exceeded"),
                {"assignmentId": "x", "maxDateOfEvents": future_iso},
            ],
        )
        self.assertEqual(autoupdate.autoupdate_invocations, 2)

    def test_non_network_exception_still_propagates(self):
        """Programming bugs (e.g. KeyError) must NOT be swallowed by the
        network-error handler — they should still crash so they get noticed."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ):
            mock_choose.return_value.choose.side_effect = KeyError("simulated bug")
            with self.assertRaises(KeyError):
                autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)

    def test_max_loop_invocations_respected_on_persistent_failure(self):
        """If the network never recovers, the loop must still terminate at
        MAX_LOOP_INVOCATIONS rather than spinning forever."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        sleep_calls = []
        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ):
            mock_choose.return_value.choose.side_effect = (
                requests.exceptions.ConnectionError("dns fail")
            )
            result = autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)

        self.assertIn(result, (0, None))
        self.assertEqual(
            autoupdate.autoupdate_invocations,
            self.secret.AUTOUPDATE_MAX_LOOP_INVOCATIONS,
        )


class TestAutoupdateApiErrorBackoff(unittest.TestCase):
    """Regression: on 2026-07-16 Tandem retired the reportsfacade endpoints in
    the EU region, so pump_event_metadata() began returning HTTP 404. get()
    only retries 401 and 500, so the ApiException propagated out of the loop
    and exited the process. Docker restarted the container roughly every two
    minutes, and because the credentials cache is lost on restart, EVERY
    restart performed a fresh login against sso.tandemdiabetes.com — hundreds
    of logins per hour from one IP, which risks a WAF ban.

    The fix keeps API errors inside the loop and backs off incrementally
    (30s, 60s, 120s, ... capped at AUTOUPDATE_DEFAULT_SLEEP_SECONDS) so the
    process stays alive, the credentials cache stays warm, and a sustained
    outage settles into one quiet poll every 5 minutes."""

    def setUp(self):
        self.secret = build_secrets(
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=6,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )

    def _drive(self, autoupdate, choose_side_effect):
        sleep_calls = []
        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.side_effect = choose_side_effect
            mock_process.return_value.process.return_value = (1, 999)
            result = autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)
        return sleep_calls, result

    def test_api_exception_does_not_crash_loop(self):
        """The production symptom: HTTP 404 from pumpeventmetadata must be
        survivable, not fatal."""
        # One failure + one success, so stop the loop after two invocations
        # rather than running past the fixtures.
        self.secret.AUTOUPDATE_MAX_LOOP_INVOCATIONS = 2
        autoupdate = TandemSourceAutoupdate(self.secret)
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()

        sleep_calls, result = self._drive(
            autoupdate,
            choose_side_effect=[
                ApiException(404, "TandemSourceApi HTTP 404 response: "),
                {"assignmentId": "test-device-1", "maxDateOfEvents": future_iso},
            ],
        )

        self.assertIn(result, (0, None))
        self.assertGreaterEqual(len(sleep_calls), 2)

    def test_backoff_grows_incrementally_and_caps_at_default_sleep(self):
        """A persistent outage must not poll at a fixed fast rate. Waits grow
        30 -> 60 -> 120 -> 240 and then hold at AUTOUPDATE_DEFAULT_SLEEP_SECONDS
        (300s = 5 minutes), never above it."""
        autoupdate = TandemSourceAutoupdate(self.secret)

        sleep_calls, _ = self._drive(
            autoupdate,
            choose_side_effect=ApiException(404, "TandemSourceApi HTTP 404 response: "),
        )

        self.assertEqual(sleep_calls, [30, 60, 120, 240, 300, 300])

    def test_backoff_resets_after_successful_iteration(self):
        """A single blip must not permanently penalize the poll rate: once a
        poll succeeds, the next failure starts again at the shortest wait."""
        # Four fixtures below, so stop after four invocations.
        self.secret.AUTOUPDATE_MAX_LOOP_INVOCATIONS = 4
        autoupdate = TandemSourceAutoupdate(self.secret)
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        device = {"assignmentId": "test-device-1", "maxDateOfEvents": future_iso}

        sleep_calls, _ = self._drive(
            autoupdate,
            choose_side_effect=[
                ApiException(502, "TandemSourceApi HTTP 502 response: "),
                ApiException(502, "TandemSourceApi HTTP 502 response: "),
                device,
                ApiException(502, "TandemSourceApi HTTP 502 response: "),
            ],
        )

        # Expected: 30 and 60 for the two failures, then the normal poll
        # interval for the successful iteration, then back to 30 — not 120 —
        # because the success reset the counter.
        self.assertEqual(
            sleep_calls[:2], [30, 60],
            "Expected the first outage to back off 30 then 60, got %r" % sleep_calls,
        )
        self.assertEqual(
            sleep_calls[-1], 30,
            "Backoff must reset to 30s after the successful poll in between, "
            "got %r (full sequence: %r)" % (sleep_calls[-1], sleep_calls),
        )

    def test_login_exception_still_propagates(self):
        """Guard: a credentials failure is NOT transient. Retrying it in-process
        would hammer the login endpoint with doomed attempts, which is exactly
        the ban risk this backoff exists to avoid. It must stay fatal so the
        user notices and fixes their config."""
        autoupdate = TandemSourceAutoupdate(self.secret)

        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ):
            mock_choose.return_value.choose.side_effect = ApiLoginException(
                401, "Invalid credentials"
            )
            with self.assertRaises(ApiLoginException):
                autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)


class TestAutoupdateSustainedFailureExit(unittest.TestCase):
    """Staying alive through an outage costs the only alarm this deployment
    has: Synology's Container Manager mails on container exit, and nothing
    watches the log stream. With the backoff swallowing API errors forever, a
    real outage (like the 2026-07-16 EU cutover) would now be silent.

    So a sustained failure escalates one final step: after
    AUTOUPDATE_API_FAILURE_MINUTES of unbroken failure, exit non-zero. Docker
    restarts, Synology sends exactly one mail per outage-hour instead of one
    per two minutes. Short blips stay silent, which is the whole point.

    This is deliberately NOT gated on AUTOUPDATE_RESTART_ON_FAILURE: that flag
    covers the pump-not-uploading watchdog, where restarting fixes nothing.
    A dead API is a different failure and deserves its own knob."""

    def _secret(self, **overrides):
        base = dict(
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=50,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
            AUTOUPDATE_API_FAILURE_MINUTES=45,
        )
        base.update(overrides)
        return build_secrets(**base)

    def _drive_with_clock(self, autoupdate, choose_side_effect):
        """Drive the loop with a fake clock that advances by each sleep, so
        simulated wall-clock time passes without the test actually waiting."""
        clock = [10_000.0]
        sleeps = []

        def fake_sleep(secs):
            sleeps.append(secs)
            clock[0] += secs

        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=fake_sleep,
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.time",
            side_effect=lambda: clock[0],
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.side_effect = choose_side_effect
            mock_process.return_value.process.return_value = (1, 999)
            result = autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=False)

        return result, sleeps, clock[0] - 10_000.0

    def test_exits_nonzero_after_sustained_api_failure(self):
        """The production scenario: a dead endpoint. After 45 simulated minutes
        of unbroken 404s the process must exit non-zero so the platform mails."""
        autoupdate = TandemSourceAutoupdate(self._secret())

        result, sleeps, elapsed = self._drive_with_clock(
            autoupdate,
            choose_side_effect=ApiException(404, "TandemSourceApi HTTP 404 response: "),
        )

        self.assertEqual(result, 1, "Expected a non-zero exit after a sustained outage")
        self.assertGreaterEqual(
            elapsed, 45 * 60,
            "Exited after only %0.0fs; must persist a full AUTOUPDATE_API_FAILURE_MINUTES "
            "before giving up" % elapsed,
        )
        self.assertLess(
            elapsed, 75 * 60,
            "Took %0.0fs to give up; backoff should reach the threshold promptly "
            "once capped" % elapsed,
        )

    def test_recovery_before_threshold_does_not_exit(self):
        """A 10-minute outage that recovers must not trigger a mail."""
        autoupdate = TandemSourceAutoupdate(self._secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=6))
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        device = {"assignmentId": "x", "maxDateOfEvents": future_iso}

        result, _, _ = self._drive_with_clock(
            autoupdate,
            choose_side_effect=[
                ApiException(503, "down"),
                ApiException(503, "down"),
                ApiException(503, "down"),
                device,
                device,
                device,
            ],
        )

        self.assertIn(result, (0, None), "A recovered outage must not exit non-zero")

    def test_failure_clock_resets_on_success(self):
        """Two separate short outages must not add up to an exit: the failure
        clock restarts from the successful poll between them."""
        autoupdate = TandemSourceAutoupdate(self._secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=12))
        future_iso = arrow.utcnow().shift(seconds=60).isoformat()
        device = {"assignmentId": "x", "maxDateOfEvents": future_iso}

        result, _, _ = self._drive_with_clock(
            autoupdate,
            choose_side_effect=[
                ApiException(503, "down"), ApiException(503, "down"),
                ApiException(503, "down"), ApiException(503, "down"),
                ApiException(503, "down"),
                device,
                ApiException(503, "down"), ApiException(503, "down"),
                ApiException(503, "down"), ApiException(503, "down"),
                ApiException(503, "down"), device,
            ],
        )

        self.assertIn(
            result, (0, None),
            "Two short outages separated by a success must not accumulate into an exit",
        )

    def test_zero_minutes_disables_the_exit(self):
        """Opt-out: 0 means never give up, for users who would rather have a
        silent process than a restarting one."""
        autoupdate = TandemSourceAutoupdate(
            self._secret(AUTOUPDATE_API_FAILURE_MINUTES=0, AUTOUPDATE_MAX_LOOP_INVOCATIONS=30)
        )

        result, _, elapsed = self._drive_with_clock(
            autoupdate,
            choose_side_effect=ApiException(404, "gone"),
        )

        self.assertIn(result, (0, None), "0 must disable the sustained-failure exit")
        self.assertGreater(
            elapsed, 45 * 60,
            "Test must simulate past the default threshold to prove it is ignored",
        )


class FakeChooseDevice:
    def __init__(self, secret, tconnect):
        self.secret = secret
        self.tconnect = tconnect

    def choose(self):
        return {
            'tconnectDeviceId': 'test-device-123',
            'maxDateOfEvents': '2025-11-18T13:00:00-05:00',
        }


class FakeProcessTimeRange:
    def __init__(self, tconnect, nightscout, tconnectDevice, pretend, secret, features=None):
        self.tconnect = tconnect
        self.nightscout = nightscout
        self.tconnectDevice = tconnectDevice
        self.pretend = pretend
        self.secret = secret
        self.features = features

    def process(self, time_start, time_end):
        return 0, None


class TestTandemSourceAutoupdate(unittest.TestCase):
    def setUp(self):
        self.secret = build_secrets(
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=2,
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=0,
            AUTOUPDATE_USE_FIXED_SLEEP=True,
            AUTOUPDATE_MAX_SLEEP_SECONDS=0,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=9999,
            AUTOUPDATE_FAILURE_MINUTES=9999,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=0,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )

    def test_process_does_not_crash_when_no_events_are_found(self):
        autoupdate = TandemSourceAutoupdate(self.secret)

        with mock.patch('tconnectsync.sync.tandemsource.autoupdate.ChooseDevice', FakeChooseDevice), \
             mock.patch('tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange', FakeProcessTimeRange), \
             mock.patch('tconnectsync.sync.tandemsource.autoupdate.time.time', return_value=arrow.get('2025-11-19T00:00:00Z').float_timestamp), \
             mock.patch('tconnectsync.sync.tandemsource.autoupdate.time.sleep', return_value=None), \
             self.assertLogs('tconnectsync.sync.tandemsource.autoupdate', level='INFO') as logs:
            result = autoupdate.process(object(), object(), pretend=False)

        self.assertEqual(result, 0)
        self.assertTrue(any('No new reported tandemsource data.' in message for message in logs.output))

    def test_process_does_not_crash_in_pretend_mode_without_successful_update_time(self):
        autoupdate = TandemSourceAutoupdate(self.secret)

        with mock.patch('tconnectsync.sync.tandemsource.autoupdate.ChooseDevice', FakeChooseDevice), \
             mock.patch('tconnectsync.sync.tandemsource.autoupdate.time.time', return_value=arrow.get('2025-11-19T00:00:00Z').float_timestamp), \
             mock.patch('tconnectsync.sync.tandemsource.autoupdate.time.sleep', return_value=None), \
             self.assertLogs('tconnectsync.sync.tandemsource.autoupdate', level='INFO') as logs:
            result = autoupdate.process(object(), object(), pretend=True)

        self.assertEqual(result, 0)
        self.assertIsNone(autoupdate.last_successful_process_time_range)
        self.assertTrue(any('No new reported tandemsource data.' in message for message in logs.output))


class TestAutoupdateFutureMaxDateOfEvents(unittest.TestCase):
    """Regression for issue #178: after the pump clock was set to 2056, Tandem
    kept reporting that maxDateOfEvents forever, so "has it advanced?" change
    detection never fired again and new events were never synced."""

    def setUp(self):
        self.secret = build_secrets(
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=0,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=3,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=180,
            AUTOUPDATE_FAILURE_MINUTES=75,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )

    def _run(self, autoupdate, max_dates, pretend=False):
        """Run one loop iteration per entry in `max_dates` (ISO strings)."""
        self.secret.AUTOUPDATE_MAX_LOOP_INVOCATIONS = len(max_dates)
        sleep_calls = []
        devices = iter([{"assignmentId": "d1", "maxDateOfEvents": d} for d in max_dates])

        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep",
            side_effect=lambda s: sleep_calls.append(s),
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process:
            mock_choose.return_value.choose.side_effect = lambda: next(devices)
            mock_process.return_value.process.return_value = (2, 999)

            autoupdate.process(_FakeTConnect(), _FakeNightscout(), pretend=pretend)

        return mock_process, sleep_calls

    def test_future_date_polls_every_cycle_without_advancing(self):
        autoupdate = TandemSourceAutoupdate(self.secret)
        future = "2056-01-14T10:40:51+00:00"

        with self.assertLogs("tconnectsync.sync.tandemsource.autoupdate", level="INFO") as logs:
            mock_process, sleep_calls = self._run(autoupdate, [future] * 3)

        # The identical future value never "advances", yet we still process each cycle.
        self.assertEqual(mock_process.return_value.process.call_count, 3)
        self.assertEqual(sleep_calls, [300, 300, 300])
        self.assertFalse(any("No new reported tandemsource data" in m for m in logs.output))
        # Warned once, not every cycle.
        self.assertEqual(sum("is in the future" in m for m in logs.output), 1)

    def test_future_date_is_not_stored_as_checkpoint(self):
        autoupdate = TandemSourceAutoupdate(self.secret)

        self._run(autoupdate, ["2056-01-14T10:40:51+00:00"])

        self.assertIsNone(autoupdate.last_max_date_with_events)
        self.assertEqual(autoupdate.time_diffs_between_updates, [])
        self.assertIsNotNone(autoupdate.last_successful_process_time_range)

    def test_future_date_ignores_rolling_average_sleep(self):
        autoupdate = TandemSourceAutoupdate(self.secret)
        autoupdate.time_diffs_between_updates = [60.0, 60.0, 60.0]

        _, sleep_calls = self._run(autoupdate, ["2056-01-14T10:40:51+00:00"])

        self.assertEqual(sleep_calls, [300])

    def test_recovers_when_date_returns_to_normal(self):
        autoupdate = TandemSourceAutoupdate(self.secret)
        sane = arrow.utcnow().shift(minutes=-5).isoformat()

        with self.assertLogs("tconnectsync.sync.tandemsource.autoupdate", level="INFO") as logs:
            mock_process, _ = self._run(
                autoupdate, ["2056-01-14T10:40:51+00:00", sane, sane]
            )

        # Cycle 1: future (process). Cycle 2: first sane value counts as new
        # (process). Cycle 3: unchanged sane value -> normal no-new-data path.
        self.assertEqual(mock_process.return_value.process.call_count, 2)
        self.assertTrue(any("no longer in the future" in m for m in logs.output))
        self.assertTrue(any("No new reported tandemsource data" in m for m in logs.output))
        self.assertIsNotNone(autoupdate.last_max_date_with_events)

    def test_pretend_mode_does_not_process(self):
        autoupdate = TandemSourceAutoupdate(self.secret)

        mock_process, sleep_calls = self._run(
            autoupdate, ["2056-01-14T10:40:51+00:00"], pretend=True
        )

        mock_process.return_value.process.assert_not_called()
        self.assertEqual(sleep_calls, [300])

    def test_modest_skew_is_not_treated_as_future(self):
        """A few hours of timezone skew is the existing, handled case; it must
        keep using normal change detection rather than the future fallback."""
        autoupdate = TandemSourceAutoupdate(self.secret)
        skewed = arrow.utcnow().shift(hours=2).isoformat()

        with self.assertLogs("tconnectsync.sync.tandemsource.autoupdate", level="INFO") as logs:
            self._run(autoupdate, [skewed])

        self.assertFalse(any("is in the future" in m for m in logs.output))
        self.assertIsNotNone(autoupdate.last_max_date_with_events)


class _Clock:
    """Simulated wall clock: time.sleep() advances time.time(), so multi-cycle
    behavior (failure thresholds, rolling averages) can be driven exactly."""

    def __init__(self, start_iso="2025-11-19T12:00:00+00:00"):
        self.now = arrow.get(start_iso).float_timestamp
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def iso(self, offset_seconds=0):
        return arrow.get(self.now + offset_seconds).isoformat()


class _SimulatedAutoupdateBase(unittest.TestCase):
    LOGGER = "tconnectsync.sync.tandemsource.autoupdate"

    def make_secret(self, **overrides):
        values = dict(
            AUTOUPDATE_DEFAULT_SLEEP_SECONDS=300,
            AUTOUPDATE_MAX_SLEEP_SECONDS=1500,
            AUTOUPDATE_UNEXPECTED_NO_INDEX_SLEEP_SECONDS=60,
            AUTOUPDATE_USE_FIXED_SLEEP=1,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=1,
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=9999,
            AUTOUPDATE_FAILURE_MINUTES=9999,
            AUTOUPDATE_RESTART_ON_FAILURE=False,
        )
        values.update(overrides)
        return build_secrets(**values)

    def run_sim(self, autoupdate, clock, max_date_fn, process_result=(1, 999),
                pretend=False, features=None):
        """Run autoupdate.process() to completion against the simulated clock.
        `max_date_fn(clock)` returns the maxDateOfEvents string for each poll.
        Returns (return_value, ProcessTimeRange mock, log output)."""
        with patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.time", side_effect=clock.time
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.time.sleep", side_effect=clock.sleep
        ), patch(
            "tconnectsync.sync.tandemsource.autoupdate.ChooseDevice"
        ) as mock_choose, patch(
            "tconnectsync.sync.tandemsource.autoupdate.ProcessTimeRange"
        ) as mock_process, self.assertLogs(self.LOGGER, level="DEBUG") as logs:
            mock_choose.return_value.choose.side_effect = lambda: {
                "assignmentId": "d1",
                "maxDateOfEvents": max_date_fn(clock),
            }
            mock_process.return_value.process.return_value = process_result

            result = autoupdate.process(
                _FakeTConnect(), _FakeNightscout(), pretend=pretend, features=features
            )

        return result, mock_process, logs.output


class TestAutoupdateNoEventIndexAlarm(_SimulatedAutoupdateBase):
    """Event index stopped changing: the pump probably isn't uploading."""

    def test_logs_error_once_threshold_exceeded_and_keeps_running(self):
        secret = self.make_secret(
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=10, AUTOUPDATE_MAX_LOOP_INVOCATIONS=3
        )
        clock = _Clock()
        stale = clock.iso(-60)

        result, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: stale
        )

        self.assertEqual(result, 0)
        self.assertTrue(any("AutoupdateNoEventIndexesDetectedError" in m for m in logs))

    def test_no_error_before_threshold(self):
        secret = self.make_secret(
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=10, AUTOUPDATE_MAX_LOOP_INVOCATIONS=2
        )
        clock = _Clock()
        stale = clock.iso(-60)

        _, _, logs = self.run_sim(TandemSourceAutoupdate(secret), clock, lambda c: stale)

        # Only 5 minutes have passed by the second poll.
        self.assertFalse(any("AutoupdateNoEventIndexesDetectedError" in m for m in logs))

    def test_restart_on_failure_returns_1(self):
        secret = self.make_secret(
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=10,
            AUTOUPDATE_RESTART_ON_FAILURE=True,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=10,
        )
        clock = _Clock()
        stale = clock.iso(-60)

        result, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: stale
        )

        self.assertEqual(result, 1)
        self.assertTrue(any("AUTOUPDATE_RESTART_ON_FAILURE" in m for m in logs))
        # Exits at the poll that crossed the threshold (t=600s), not later.
        self.assertEqual(clock.sleeps, [300, 300])


class TestAutoupdateNoNewDataAlarm(_SimulatedAutoupdateBase):
    """Event indexes seen, but the API never returned data for them (or no
    seqnum was ever reported): the second alarm."""

    def test_logs_error_when_api_returns_no_data_for_too_long(self):
        secret = self.make_secret(
            AUTOUPDATE_FAILURE_MINUTES=10, AUTOUPDATE_MAX_LOOP_INVOCATIONS=3
        )
        clock = _Clock()
        stale = clock.iso(-60)

        # No event seqnum returned, so last_event_time never gets set and the
        # first alarm can't mask this one.
        result, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: stale,
            process_result=(0, None),
        )

        self.assertEqual(result, 0)
        self.assertTrue(any("AutoupdateNoNewDataDetectedError" in m for m in logs))
        self.assertFalse(any("AutoupdateNoEventIndexesDetectedError" in m for m in logs))

    def test_restart_on_failure_returns_1(self):
        secret = self.make_secret(
            AUTOUPDATE_FAILURE_MINUTES=10,
            AUTOUPDATE_RESTART_ON_FAILURE=True,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=10,
        )
        clock = _Clock()
        stale = clock.iso(-60)

        result, _, _ = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: stale,
            process_result=(0, None),
        )

        self.assertEqual(result, 1)

    def test_no_error_without_a_successful_process_time_range(self):
        """In pretend mode nothing is ever processed, so there is no baseline
        to measure API silence against."""
        secret = self.make_secret(
            AUTOUPDATE_FAILURE_MINUTES=1, AUTOUPDATE_MAX_LOOP_INVOCATIONS=3
        )
        clock = _Clock()
        stale = clock.iso(-60)

        _, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: stale, pretend=True
        )

        self.assertFalse(any("AutoupdateNoNewDataDetectedError" in m for m in logs))


class TestAutoupdateUnexpectedNoIndexChange(_SimulatedAutoupdateBase):
    def test_third_consecutive_no_change_poll_uses_short_sleep(self):
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=4)
        clock = _Clock()
        stale = clock.iso(-60)

        result, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: stale
        )

        # new data, then three no-change polls; the third trips the short sleep.
        self.assertEqual(clock.sleeps, [300, 300, 300, 60])
        self.assertTrue(any("AutoupdateNoIndexChangeWarning" in m for m in logs))
        # The early-exit path must still honor AUTOUPDATE_MAX_LOOP_INVOCATIONS.
        self.assertEqual(result, 0)

    def test_new_data_resets_the_no_change_streak(self):
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=7)
        clock = _Clock()
        start = clock.now
        stale = clock.iso(-60)

        def max_date(c):
            # Polls land at 0, 300, 600, 900 (then 60s apart: 960, 1020, 1080).
            # Advance the reported max date only at the 7th poll (t=1080).
            if c.now >= start + 1080:
                return c.iso(-30)
            return stale

        autoupdate = TandemSourceAutoupdate(secret)
        self.run_sim(autoupdate, clock, max_date)

        # Streak reached the short-sleep state, then the new data cleared it.
        self.assertEqual(autoupdate.time_diffs_between_attempts, [])
        self.assertEqual(clock.sleeps[-1], 300)

    def test_api_success_clears_failure_counters_on_the_short_sleep_path(self):
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=4)
        clock = _Clock()
        stale = clock.iso(-60)
        autoupdate = TandemSourceAutoupdate(secret)
        autoupdate.consecutive_failures = 2
        autoupdate.first_failure_time = clock.now - 100

        self.run_sim(autoupdate, clock, lambda c: stale)

        self.assertEqual(autoupdate.consecutive_failures, 0)
        self.assertIsNone(autoupdate.first_failure_time)


class TestAutoupdateSleepCalculation(_SimulatedAutoupdateBase):
    def _no_change_iteration(self, secret, diffs):
        """One poll with unchanged data, so the rolling list isn't appended to."""
        clock = _Clock()
        autoupdate = TandemSourceAutoupdate(secret)
        autoupdate.time_diffs_between_updates = list(diffs)
        autoupdate.last_max_date_with_events = clock.now - 60
        self.run_sim(autoupdate, clock, lambda c: c.iso(-60))
        return autoupdate, clock

    def test_uses_rolling_average_with_three_or_more_samples(self):
        secret = self.make_secret(AUTOUPDATE_USE_FIXED_SLEEP=0)
        _, clock = self._no_change_iteration(secret, [100.0, 200.0, 300.0])
        self.assertEqual(clock.sleeps, [200.0])

    def test_uses_default_sleep_with_fewer_than_three_samples(self):
        secret = self.make_secret(AUTOUPDATE_USE_FIXED_SLEEP=0)
        _, clock = self._no_change_iteration(secret, [10.0, 10.0])
        self.assertEqual(clock.sleeps, [300])

    def test_rolling_average_is_capped_at_max_sleep(self):
        secret = self.make_secret(AUTOUPDATE_USE_FIXED_SLEEP=0)
        _, clock = self._no_change_iteration(secret, [5000.0, 5000.0, 5000.0])
        self.assertEqual(clock.sleeps, [1500])

    def test_fixed_sleep_ignores_rolling_average(self):
        secret = self.make_secret(AUTOUPDATE_USE_FIXED_SLEEP=1)
        _, clock = self._no_change_iteration(secret, [10.0] * 5)
        self.assertEqual(clock.sleeps, [300])

    def test_rolling_list_keeps_only_latest_ten(self):
        secret = self.make_secret(AUTOUPDATE_USE_FIXED_SLEEP=0)
        clock = _Clock()
        autoupdate = TandemSourceAutoupdate(secret)
        autoupdate.time_diffs_between_updates = [float(n) for n in range(1, 11)]
        autoupdate.last_max_date_with_events = clock.now - 100
        autoupdate.last_event_seqnum = 1

        # New data: appends one diff (11 entries), which must be trimmed to 10.
        self.run_sim(autoupdate, clock, lambda c: c.iso(-10))

        self.assertEqual(len(autoupdate.time_diffs_between_updates), 10)
        self.assertNotIn(1.0, autoupdate.time_diffs_between_updates)

    def test_steady_new_data_converges_on_observed_cadence(self):
        """Happy path over several cycles: every poll finds new data, and the
        sleep follows the observed gap once there are three samples."""
        secret = self.make_secret(
            AUTOUPDATE_USE_FIXED_SLEEP=0, AUTOUPDATE_MAX_LOOP_INVOCATIONS=4
        )
        clock = _Clock()

        _, mock_process, _ = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: c.iso(-10)
        )

        self.assertEqual(mock_process.return_value.process.call_count, 4)
        # Each recorded gap is 310s (300s sleep + the 10s max-date offset).
        self.assertEqual(clock.sleeps, [300, 300, 300, 310])


class TestAutoupdateFeaturesPassthrough(_SimulatedAutoupdateBase):
    def test_default_features_used_when_none_given(self):
        from tconnectsync.features import DEFAULT_FEATURES

        clock = _Clock()
        _, mock_process, _ = self.run_sim(
            TandemSourceAutoupdate(self.make_secret()), clock, lambda c: c.iso(-60)
        )

        self.assertEqual(mock_process.call_args.kwargs["features"], DEFAULT_FEATURES)

    def test_explicit_features_passed_through(self):
        clock = _Clock()
        features = ["BASAL"]
        _, mock_process, _ = self.run_sim(
            TandemSourceAutoupdate(self.make_secret()), clock, lambda c: c.iso(-60),
            features=features,
        )

        self.assertEqual(mock_process.call_args.kwargs["features"], features)


class TestAutoupdateFutureDateTransitions(_SimulatedAutoupdateBase):
    def test_sane_then_future_then_same_sane_keeps_checkpoint(self):
        """The real-world sequence from #178, with the date going back to the
        value we had before the blip: the checkpoint survives the bad value, so
        the unchanged date is correctly treated as no new data."""
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=3)
        clock = _Clock()
        sane = clock.iso(-60)
        dates = iter([sane, "2056-01-14T10:40:51+00:00", sane])

        autoupdate = TandemSourceAutoupdate(secret)
        _, mock_process, logs = self.run_sim(autoupdate, clock, lambda c: next(dates))

        # poll 1: new; poll 2: future fallback; poll 3: unchanged -> no process.
        self.assertEqual(mock_process.return_value.process.call_count, 2)
        self.assertEqual(
            autoupdate.last_max_date_with_events, arrow.get(sane).float_timestamp
        )
        self.assertTrue(any("no longer in the future" in m for m in logs))
        self.assertTrue(any("No new reported tandemsource data" in m for m in logs))
        self.assertFalse(autoupdate.warned_future_max_date)

    def test_warning_repeats_if_the_bad_date_comes_back(self):
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=4)
        clock = _Clock()
        future = "2056-01-14T10:40:51+00:00"
        dates = iter([future, clock.iso(-60), clock.iso(-30), future])

        _, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: next(dates)
        )

        self.assertEqual(sum("is in the future" in m for m in logs), 2)

    def test_future_date_within_tolerance_uses_normal_detection(self):
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=2)
        clock = _Clock()
        # 23h ahead: inside the 24h tolerance, so it is a real (skewed) value.
        skewed = clock.iso(23 * 3600)

        autoupdate = TandemSourceAutoupdate(secret)
        _, mock_process, logs = self.run_sim(autoupdate, clock, lambda c: skewed)

        self.assertEqual(mock_process.return_value.process.call_count, 1)
        self.assertFalse(any("is in the future" in m for m in logs))

    def test_future_date_beyond_tolerance_is_ignored(self):
        secret = self.make_secret(AUTOUPDATE_MAX_LOOP_INVOCATIONS=2)
        clock = _Clock()
        bad = clock.iso(25 * 3600)

        _, mock_process, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: bad
        )

        self.assertEqual(mock_process.return_value.process.call_count, 2)
        self.assertTrue(any("is in the future" in m for m in logs))

    def test_future_date_does_not_trigger_stall_alarms(self):
        """Polling every cycle is itself 'successful', so neither failure alarm
        should fire just because the reported index never advances."""
        secret = self.make_secret(
            AUTOUPDATE_NO_DATA_FAILURE_MINUTES=10,
            AUTOUPDATE_FAILURE_MINUTES=10,
            AUTOUPDATE_RESTART_ON_FAILURE=True,
            AUTOUPDATE_MAX_LOOP_INVOCATIONS=6,
        )
        clock = _Clock()

        result, _, logs = self.run_sim(
            TandemSourceAutoupdate(secret), clock, lambda c: "2056-01-14T10:40:51+00:00"
        )

        self.assertEqual(result, 0)
        self.assertFalse(any("Error" in m and "Autoupdate" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
