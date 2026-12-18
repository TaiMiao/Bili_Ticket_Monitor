"""Offline regression tests. Run with python -m unittest discover -s test -v."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import logging
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock


MODULE_PATH = Path(__file__).resolve().parents[1] / "bili_ticket_monitor.py"
SPEC = importlib.util.spec_from_file_location("bili_monitor_under_test", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
monitor_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = monitor_module
SPEC.loader.exec_module(monitor_module)


def make_settings(**overrides):
    values = dict(
        ticket_id="offline-test",
        api_url="http://127.0.0.1:1/unused",
        interval=2.0,
        timeout=1.0,
        log_enabled=False,
        log_file="unused.log",
        redraw=False,
        max_polls=1,
    )
    values.update(overrides)
    return monitor_module.Settings(**values)


def make_monitor():
    logger = mock.Mock(spec=logging.Logger)
    console = monitor_module.Console(redraw=False, stream=io.StringIO())
    return monitor_module.Monitor(make_settings(), console, logger)


class TicketBoardTests(unittest.TestCase):
    def setUp(self):
        self.original = monitor_module.Ticket("evening", "A", "sold out")
        self.changed = monitor_module.Ticket("evening", "A", "available")
        self.added = monitor_module.Ticket("evening", "B", "available")

    def test_nonconsecutive_addition_requires_fresh_confirmation(self):
        board = monitor_module.TicketBoard(confirm_updates=2, confirm_removals=3)
        board.seed([self.original])
        self.assertEqual(board.update([self.original, self.added]), [])
        self.assertEqual(board.update([]), [])
        self.assertNotIn(self.added.key, board._pending)
        self.assertEqual(board.update([self.original, self.added]), [])
        changes = board.update([self.original, self.added])
        self.assertEqual([(c.kind, c.desc) for c in changes], [("新增", "B")])

    def test_nonconsecutive_status_requires_fresh_confirmation(self):
        board = monitor_module.TicketBoard(confirm_updates=2, confirm_removals=3)
        board.seed([self.original])
        self.assertEqual(board.update([self.changed]), [])
        self.assertEqual(board.update([]), [])
        self.assertNotIn(self.original.key, board._pending)
        self.assertEqual(board.update([self.changed]), [])
        changes = board.update([self.changed])
        self.assertEqual([(c.kind, c.old, c.new) for c in changes],
                         [("状态变化", "sold out", "available")])

    def test_original_status_interrupts_pending_change(self):
        board = monitor_module.TicketBoard(confirm_updates=2)
        board.seed([self.original])
        self.assertEqual(board.update([self.changed]), [])
        self.assertEqual(board.update([self.original]), [])
        self.assertEqual(board.update([self.changed]), [])
        self.assertEqual(len(board.update([self.changed])), 1)

    def test_consecutive_addition_and_status_confirm_together(self):
        board = monitor_module.TicketBoard(confirm_updates=2)
        board.seed([self.original])
        self.assertEqual(board.update([self.changed, self.added]), [])
        changes = board.update([self.changed, self.added])
        self.assertEqual({(c.kind, c.desc) for c in changes},
                         {("状态变化", "A"), ("新增", "B")})
        self.assertEqual(board.pending, 0)
        self.assertEqual(board.update([self.changed, self.added]), [])

    def test_different_candidate_status_restarts_confirmation(self):
        board = monitor_module.TicketBoard(confirm_updates=2)
        board.seed([self.original])
        other = monitor_module.Ticket("evening", "A", "coming soon")
        for observation in (self.changed, other, self.changed):
            self.assertEqual(board.update([observation]), [])
        changes = board.update([self.changed])
        self.assertEqual([(c.old, c.new) for c in changes], [("sold out", "available")])

    def test_consecutive_missing_observations_confirm_removal(self):
        board = monitor_module.TicketBoard(confirm_removals=2)
        board.seed([self.original])
        self.assertEqual(board.update([]), [])
        self.assertEqual([c.kind for c in board.update([])], ["移除"])

    def test_empty_monitor_payload_interrupts_pending_without_removal(self):
        for candidate in (self.changed, self.added):
            with self.subTest(candidate=candidate.desc):
                monitor = make_monitor()
                monitor.board = monitor_module.TicketBoard(2, 2)
                monitor._accept("event", [self.original])
                observed = [candidate] if candidate.key == self.original.key else [self.original, candidate]
                monitor._accept("event", observed)
                self.assertTrue(monitor.board._pending)
                monitor.logger.reset_mock()
                monitor._accept("event", [])
                monitor._accept("event", [])
                self.assertFalse(monitor.board._pending)
                self.assertIn(self.original.key, monitor.board._confirmed)
                self.assertEqual(monitor.tickets, [])
                monitor._accept("event", observed)
                monitor.logger.info.assert_not_called()
                monitor._accept("event", observed)
                monitor.logger.info.assert_called_once()


class HttpBehaviorTests(unittest.TestCase):
    def test_retry_after_429_is_returned_after_one_network_request(self):
        class Handler(BaseHTTPRequestHandler):
            requests_seen = 0

            def do_GET(self):
                type(self).requests_seen += 1
                self.send_response(429)
                self.send_header("Retry-After", "3600")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        session = monitor_module.Monitor._build_session()
        session.trust_env = False
        try:
            # A broken policy still fails promptly instead of sleeping for an hour.
            with mock.patch.object(monitor_module.Retry, "sleep") as retry_sleep:
                response = session.get(
                    f"http://127.0.0.1:{server.server_port}/ticket", timeout=2
                )
                try:
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(Handler.requests_seen, 1)
                    retry_sleep.assert_not_called()
                finally:
                    response.close()
        finally:
            session.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        self.assertFalse(thread.is_alive())

    def poll_http_error(self, status, *, failures=0, error_count=0):
        monitor = make_monitor()
        monitor.failures = failures
        monitor.error_count = error_count
        monitor.last_error = "previous error" if failures else ""
        response = monitor_module.requests.Response()
        response.status_code = status
        error = monitor_module.requests.HTTPError(f"HTTP {status}", response=response)
        with mock.patch.object(monitor, "_fetch", side_effect=error):
            monitor._poll(mock.Mock())
        return monitor

    def test_412_is_fatal_and_counts_one_error(self):
        monitor = self.poll_http_error(412)
        self.assertTrue(monitor.fatal)
        self.assertTrue(monitor.stop.is_set())
        self.assertEqual((monitor.failures, monitor.error_count), (1, 1))
        monitor.logger.error.assert_called_once()

    def test_500_counts_error_without_stopping(self):
        monitor = self.poll_http_error(500, failures=1, error_count=3)
        self.assertFalse(monitor.fatal)
        self.assertFalse(monitor.stop.is_set())
        self.assertEqual((monitor.failures, monitor.error_count), (2, 4))
        self.assertIn("500", monitor.last_error)
        monitor.logger.error.assert_called_once()

    def test_429_has_no_error_or_log(self):
        monitor = self.poll_http_error(429)
        self.assertEqual((monitor.failures, monitor.error_count), (0, 0))
        self.assertFalse(monitor.fatal)
        self.assertFalse(monitor.stop.is_set())
        self.assertEqual(monitor.logger.mock_calls, [])

    def test_429_preserves_existing_failure_state(self):
        monitor = self.poll_http_error(429, failures=2, error_count=5)
        self.assertEqual((monitor.failures, monitor.error_count), (2, 5))
        self.assertEqual(monitor.last_error, "previous error")
        self.assertEqual(monitor.logger.mock_calls, [])

    def test_fetch_closes_response_on_success_http_error_and_bad_json(self):
        for outcome in ("success", "http_error", "bad_json"):
            with self.subTest(outcome=outcome):
                monitor = make_monitor()
                response = mock.MagicMock(spec=monitor_module.requests.Response)
                response.__enter__.return_value = response
                response.__exit__.side_effect = lambda *args: response.close()
                response.status_code = 200
                response.json.return_value = {"code": 0, "data": {}}
                expected_exception = None
                if outcome == "http_error":
                    response.status_code = 500
                    response.raise_for_status.side_effect = monitor_module.requests.HTTPError(
                        "HTTP 500", response=response
                    )
                    expected_exception = monitor_module.requests.HTTPError
                elif outcome == "bad_json":
                    response.json.side_effect = ValueError("bad JSON")
                    expected_exception = monitor_module.ApiError
                session = mock.Mock()
                session.get.return_value = response
                if expected_exception:
                    with self.assertRaises(expected_exception):
                        monitor._fetch(session)
                else:
                    self.assertEqual(monitor._fetch(session), {"code": 0, "data": {}})
                response.close.assert_called_once()

    def test_run_closes_session_when_console_cleanup_raises(self):
        monitor = make_monitor()
        session = mock.Mock()
        with (
            mock.patch.object(monitor, "_build_session", return_value=session),
            mock.patch.object(monitor, "_poll"),
            mock.patch.object(monitor, "_render"),
            mock.patch.object(monitor.console, "end_line", side_effect=RuntimeError("cleanup failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                monitor.run()
        session.close.assert_called_once()


class PayloadValidationTests(unittest.TestCase):
    def test_screen_names_status_formats_and_duplicate_tickets(self):
        payload = {"code": 0, "data": {
            "name": "  Offline event  ",
            "screen_list": [
                {"name": " day one ", "ticket_list": [
                    {"desc": " A ", "sale_flag": {"display_name": " available "}},
                    {"desc": "A", "sale_flag": "ignored duplicate"},
                    {"desc": "B", "sale_flag": "sold out"},
                    {"desc": "", "sale_flag": "invalid"},
                    None,
                ]},
                {"screen_name": "day two", "ticket_list": [
                    {"name": "A", "sale_flag": None},
                ]},
            ],
            "ticket_list": [{"desc": "standalone", "sale_flag": "available"}],
        }}
        name, tickets = monitor_module.parse_tickets(payload)
        self.assertEqual(name, "Offline event")
        self.assertEqual([(t.screen, t.desc, t.status) for t in tickets], [
            ("day one", "A", "available"),
            ("day one", "B", "sold out"),
            ("day two", "A", "未知"),
            ("", "standalone", "available"),
        ])

    def test_falsey_non_object_data_is_rejected(self):
        for data in ([], False, 0):
            with self.subTest(data=data):
                with self.assertRaises(monitor_module.ApiError):
                    monitor_module.parse_tickets({"code": 0, "data": data})

    def test_null_or_missing_data_allows_empty_result(self):
        for payload in ({"code": 0, "data": None}, {"code": 0}):
            with self.subTest(payload=payload):
                name, tickets = monitor_module.parse_tickets(payload)
                self.assertTrue(name)
                self.assertEqual(tickets, [])


class TextAndLoggingTests(unittest.TestCase):
    def test_clean_text_removes_terminal_control_characters(self):
        cleaned = monitor_module.clean_text("甲\r乙\n丙\x1b[31m丁\x00戊\x07己\x7f庚")
        self.assertNotRegex(cleaned, r"[\x00-\x1f\x7f]")
        for char in "甲乙丙丁戊己庚":
            self.assertIn(char, cleaned)

    def test_clean_text_normalizes_spaces_none_and_limit(self):
        self.assertEqual(monitor_module.clean_text("  A\t\u00a0\u3000B  "), "A B")
        self.assertEqual(monitor_module.clean_text(None), "")
        self.assertEqual(monitor_module.clean_text("abcdef", limit=3), "abc")

    def test_setup_logging_closes_replaced_file_handler(self):
        logger = logging.getLogger("bili_ticket_monitor")
        previous_handlers = list(logger.handlers)
        previous_level, previous_propagate = logger.level, logger.propagate
        for handler in previous_handlers:
            logger.removeHandler(handler)
        try:
            with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as cleanup:
                settings = make_settings(log_enabled=True, log_file=str(Path(directory) / "test.log"))
                first = monitor_module.setup_logging(settings)
                old_handler = first.handlers[0]
                cleanup.callback(old_handler.close)
                old_stream = old_handler.stream
                second = monitor_module.setup_logging(settings)
                cleanup.callback(second.handlers[0].close)
                self.assertIs(first, second)
                self.assertEqual(len(second.handlers), 1)
                self.assertNotIn(old_handler, second.handlers)
                self.assertTrue(old_stream.closed)
                self.assertTrue(old_handler._closed)
                current_handler = second.handlers[0]
                current_stream = current_handler.stream
                monitor_module.setup_logging(make_settings())
                self.assertTrue(current_stream.closed)
                self.assertTrue(current_handler._closed)
                self.assertIsInstance(logger.handlers[0], logging.NullHandler)
        finally:
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()
            for handler in previous_handlers:
                logger.addHandler(handler)
            logger.setLevel(previous_level)
            logger.propagate = previous_propagate


if __name__ == "__main__":
    unittest.main()
