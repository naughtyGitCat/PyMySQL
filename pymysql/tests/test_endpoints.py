import errno
import socket
import struct
import threading
import time
import unittest
import warnings
from unittest import mock

import pymysql
from pymysql.constants import CLIENT


def _packet(payload, sequence):
    return struct.pack("<I", len(payload))[:3] + bytes([sequence]) + payload


def _ok_packet(sequence):
    payload = b"\x00\x00\x00" + struct.pack("<H", 0) + struct.pack("<H", 0)
    return _packet(payload, sequence)


def _error_packet(code, message, sequence):
    payload = b"\xff" + struct.pack("<H", code) + b"#28000" + message.encode()
    return _packet(payload, sequence)


def _greeting_packet():
    salt = b"0123456789abcdefghij"
    capabilities = (
        CLIENT.PROTOCOL_41
        | CLIENT.TRANSACTIONS
        | CLIENT.SECURE_CONNECTION
        | CLIENT.PLUGIN_AUTH
    )
    payload = (
        b"\x0a"
        + b"8.0.0-fake\x00"
        + struct.pack("<I", 1)
        + salt[:8]
        + b"\x00"
        + struct.pack("<H", capabilities & 0xFFFF)
        + b"\x2d"
        + struct.pack("<H", 0)
        + struct.pack("<H", capabilities >> 16)
        + bytes([21])
        + b"\x00" * 10
        + salt[8:20]
        + b"\x00"
        + b"mysql_native_password\x00"
    )
    return _packet(payload, 0)


def _recv_exact(conn, size):
    chunks = []
    while size:
        chunk = conn.recv(size)
        if not chunk:
            return None
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _recv_packet(conn):
    header = _recv_exact(conn, 4)
    if header is None:
        return None
    size = header[0] | (header[1] << 8) | (header[2] << 16)
    payload = _recv_exact(conn, size)
    if payload is None:
        return None
    return header[3], payload


class FakeMySQLServer:
    """Tiny MySQL-protocol server used only by the endpoint tests."""

    def __init__(
        self, behavior="normal", fail_first=0, error_code=1040, trickle_interval=0.05
    ):
        self.behavior = behavior
        self.fail_first = fail_first
        self.error_code = error_code
        self.trickle_interval = trickle_interval
        self.accepts = 0
        self.queries = []
        self._lock = threading.Lock()
        self._stop = threading.Event()

        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self._listener.settimeout(0.1)
        self.host, self.port = self._listener.getsockname()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                self.accepts += 1
                accept_number = self.accepts
            threading.Thread(
                target=self._handle, args=(conn, accept_number), daemon=True
            ).start()

    def _handle(self, conn, accept_number):
        conn.settimeout(10)
        try:
            if self.behavior == "silent":
                self._stop.wait(10)
                return
            if self.behavior == "partial":
                conn.sendall(_packet(b"\x00" * 100, 0)[:6])
                self._stop.wait(10)
                return
            if self.behavior == "malformed":
                conn.sendall(_packet(b"\x09", 0))
                return
            if self.behavior == "greeting_error":
                conn.sendall(_error_packet(self.error_code, "Too many connections", 0))
                return
            if accept_number <= self.fail_first:
                return

            if self.behavior == "trickle":
                self._send_trickled_greeting(conn)
            else:
                conn.sendall(_greeting_packet())
            if _recv_packet(conn) is None:
                return
            if self.behavior == "auth_error":
                conn.sendall(_error_packet(1045, "Access denied for test", 2))
                return
            conn.sendall(_ok_packet(2))

            while not self._stop.is_set():
                packet = _recv_packet(conn)
                if packet is None:
                    return
                _, payload = packet
                if not payload:
                    return
                command = payload[0]
                if command == 0x01:  # COM_QUIT
                    return
                with self._lock:
                    self.queries.append(payload[1:])
                conn.sendall(_ok_packet(1))
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _send_trickled_greeting(self, conn):
        packet = _greeting_packet()
        conn.sendall(packet[:4])
        for value in packet[4:]:
            if self._stop.is_set():
                return
            conn.sendall(bytes([value]))
            time.sleep(self.trickle_interval)


class FakeClock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


class EndpointSelectorTest(unittest.TestCase):
    def test_parses_supported_forms(self):
        selector = pymysql.EndpointSelector(
            ["LOCALHOST:3306", ("db.example.", 3307), "[::1]:3308"]
        )
        self.assertEqual(
            selector.endpoints,
            (("localhost", 3306), ("db.example", 3307), ("::1", 3308)),
        )
        self.assertEqual(len(selector), 3)
        self.assertEqual(list(selector), list(selector.endpoints))

    def test_canonical_duplicates_are_rejected(self):
        with self.assertRaises(ValueError):
            pymysql.EndpointSelector([("a.example", 3306), ("A.EXAMPLE", 3306)])
        with self.assertRaises(ValueError):
            pymysql.EndpointSelector([("::1", 3306), ("0:0:0:0:0:0:0:1", 3306)])

    def test_invalid_inputs_are_rejected(self):
        for value in (
            [],
            [("", 3306)],
            [("a.example", 0)],
            [("a.example", 65536)],
            ["a.example"],
            ["[::1]3306"],
            ["::1:3306"],
            [("bad host", 3306)],
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pymysql.EndpointSelector(value)

        for value in (
            [("a.example", True)],
            [("a.example", "3306")],
            [123],
            [None],
        ):
            with self.subTest(value=value), self.assertRaises(TypeError):
                pymysql.EndpointSelector(value)

        with (
            self.subTest(value=[("a.example", 3306, 1)]),
            self.assertRaises(ValueError),
        ):
            pymysql.EndpointSelector([("a.example", 3306, 1)])

        with self.assertRaises(TypeError):
            pymysql.EndpointSelector("a.example:3306")
        with self.assertRaises(TypeError):
            pymysql.EndpointSelector(["a.example:3306"], cooldown="1")
        with self.assertRaises(ValueError):
            pymysql.EndpointSelector(["a.example:3306"], cooldown=-1)
        with self.assertRaises(TypeError):
            pymysql.EndpointSelector(["a.example:3306"], clock=object())

    def test_non_finite_cooldown_is_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pymysql.EndpointSelector(["a.example:3306"], cooldown=value)

    def test_strategy_defaults_to_round_robin_and_is_normalized(self):
        endpoints = [("a.example", 3306), ("b.example", 3306)]
        self.assertEqual(pymysql.EndpointSelector(endpoints).strategy, "round-robin")
        for value in ("round-robin", "ROUND-ROBIN", "RoundRobin", "roundrobin"):
            with self.subTest(value=value):
                selector = pymysql.EndpointSelector(endpoints, strategy=value)
                self.assertEqual(selector.strategy, "round-robin")
        for value in ("failover", "FAILOVER", "FailOver"):
            with self.subTest(value=value):
                selector = pymysql.EndpointSelector(endpoints, strategy=value)
                self.assertEqual(selector.strategy, "failover")

    def test_invalid_strategy_is_rejected(self):
        endpoints = [("a.example", 3306)]
        for value in (
            "",
            "fail-over",
            "round_robin",
            "round robin",
            " failover",
            "failover ",
            "primary",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError) as caught:
                pymysql.EndpointSelector(endpoints, strategy=value)
            self.assertIn("strategy", str(caught.exception))
            self.assertIn(repr(value), str(caught.exception))

        for value in (None, 1, b"failover", ["failover"]):
            with self.subTest(value=value), self.assertRaises(TypeError):
                pymysql.EndpointSelector(endpoints, strategy=value)

    def test_failover_without_endpoints_is_rejected(self):
        with self.assertRaises(ValueError):
            pymysql.EndpointSelector([], strategy="failover")

    def test_failover_uses_priority_order_without_advancing_a_cursor(self):
        endpoints = [("a.example", 3306), ("b.example", 3306), ("c.example", 3307)]
        selector = pymysql.EndpointSelector(endpoints, strategy="failover")
        expected = tuple(endpoints)
        self.assertEqual(tuple(selector._begin_connection()), expected)
        self.assertEqual(tuple(selector._begin_connection()), expected)
        self.assertEqual(selector._cursor, 0)

    def test_explicit_round_robin_keeps_rotating_the_cursor(self):
        endpoints = [("a.example", 3306), ("b.example", 3306)]
        selector = pymysql.EndpointSelector(endpoints, strategy="ROUND-ROBIN")
        self.assertEqual(
            tuple(selector._begin_connection()),
            (("a.example", 3306), ("b.example", 3306)),
        )
        self.assertEqual(
            tuple(selector._begin_connection()),
            (("b.example", 3306), ("a.example", 3306)),
        )
        self.assertEqual(selector._cursor, 0)

    def test_connect_requires_selector_and_rejects_unix_socket(self):
        with self.assertRaises(TypeError):
            pymysql.connect(endpoints=[("a.example", 3306)], user="u")
        selector = pymysql.EndpointSelector([("a.example", 3306)])
        with self.assertRaises(ValueError):
            pymysql.connect(endpoints=selector, unix_socket="/tmp/test.sock", user="u")


class EndpointConnectionTest(unittest.TestCase):
    def connect(self, selector, **kwargs):
        kwargs.setdefault("user", "test-user")
        kwargs.setdefault("password", "test-pass")
        kwargs.setdefault("connect_timeout", 5)
        return pymysql.connect(endpoints=selector, **kwargs)

    def test_single_endpoint_behavior_is_unchanged(self):
        server = FakeMySQLServer()
        self.addCleanup(server.close)

        conn = pymysql.connect(
            host=server.host,
            port=server.port,
            user="test-user",
            password="test-pass",
            connect_timeout=5,
        )
        self.addCleanup(lambda: conn.open and conn.close())
        self.assertEqual(conn.host, server.host)
        self.assertEqual(conn.port, server.port)
        self.assertTrue(conn.get_host_info().startswith("socket "))
        self.assertEqual(server.accepts, 1)

    def test_rotation_happens_per_physical_connection(self):
        first = FakeMySQLServer()
        second = FakeMySQLServer()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        selector = pymysql.EndpointSelector(
            [(first.host, first.port), (second.host, second.port)]
        )

        conn1 = self.connect(selector)
        self.addCleanup(lambda: conn1.open and conn1.close())
        self.assertEqual(conn1.host, first.host)
        self.assertEqual(conn1.port, first.port)

        with conn1.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.execute("SELECT 2")
        self.assertEqual(len(first.queries), 3)  # SET NAMES plus two statements
        self.assertEqual(second.accepts, 0)

        conn2 = self.connect(selector)
        self.addCleanup(lambda: conn2.open and conn2.close())
        self.assertEqual(conn2.host, second.host)
        self.assertEqual(conn2.port, second.port)
        self.assertEqual(second.accepts, 1)

    def test_explicit_round_robin_rotates_new_connections(self):
        first = FakeMySQLServer()
        second = FakeMySQLServer()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        selector = pymysql.EndpointSelector(
            [(first.host, first.port), (second.host, second.port)],
            strategy="RoundRobin",
        )

        conn1 = self.connect(selector)
        self.addCleanup(lambda: conn1.open and conn1.close())
        self.assertEqual(conn1.port, first.port)

        conn2 = self.connect(selector)
        self.addCleanup(lambda: conn2.open and conn2.close())
        self.assertEqual(conn2.port, second.port)

        self.assertEqual(first.accepts, 1)
        self.assertEqual(second.accepts, 1)

    def test_failover_sends_every_new_connection_to_the_first_endpoint(self):
        first = FakeMySQLServer()
        second = FakeMySQLServer()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        selector = pymysql.EndpointSelector(
            [(first.host, first.port), (second.host, second.port)],
            strategy="failover",
        )

        for _ in range(3):
            conn = self.connect(selector)
            self.addCleanup(lambda conn=conn: conn.open and conn.close())
            self.assertEqual(conn.host, first.host)
            self.assertEqual(conn.port, first.port)

        self.assertEqual(first.accepts, 3)
        self.assertEqual(second.accepts, 0)

    def test_failover_order_cooldown_and_failback(self):
        primary = FakeMySQLServer(fail_first=1)
        standby = FakeMySQLServer()
        self.addCleanup(primary.close)
        self.addCleanup(standby.close)
        clock = FakeClock()
        selector = pymysql.EndpointSelector(
            [(primary.host, primary.port), (standby.host, standby.port)],
            strategy="failover",
            cooldown=1.0,
            clock=clock,
        )

        conn1 = self.connect(selector)
        self.addCleanup(lambda: conn1.open and conn1.close())
        self.assertEqual(conn1.port, standby.port)
        self.assertEqual(primary.accepts, 1)
        self.assertEqual(standby.accepts, 1)

        # While the primary is cooling it must be skipped without network I/O.
        conn2 = self.connect(selector)
        self.addCleanup(lambda: conn2.open and conn2.close())
        self.assertEqual(conn2.port, standby.port)
        self.assertEqual(primary.accepts, 1)
        self.assertEqual(standby.accepts, 2)

        # After the cooldown expires a new connection tries the primary again.
        clock.value += 1.1
        conn3 = self.connect(selector)
        self.addCleanup(lambda: conn3.open and conn3.close())
        self.assertEqual(conn3.port, primary.port)
        self.assertEqual(primary.accepts, 2)
        self.assertEqual(standby.accepts, 2)

        # Failback does not migrate or replay the existing standby session.
        primary_before = len(primary.queries)
        with conn1.cursor() as cursor:
            standby_before = len(standby.queries)
            cursor.execute("SELECT 1")
        self.assertGreater(len(standby.queries), standby_before)
        self.assertEqual(len(primary.queries), primary_before)

    def test_ping_reconnect_rotates(self):
        first = FakeMySQLServer()
        second = FakeMySQLServer()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        selector = pymysql.EndpointSelector(
            [(first.host, first.port), (second.host, second.port)]
        )

        conn = self.connect(selector)
        self.addCleanup(lambda: conn.open and conn.close())
        self.assertEqual(conn.host, first.host)

        conn._force_close()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            conn.ping(reconnect=True)

        self.assertEqual(conn.host, second.host)
        self.assertEqual(second.accepts, 1)

    def test_failover_on_connection_refused(self):
        server = FakeMySQLServer()
        self.addCleanup(server.close)

        closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        closed.bind(("127.0.0.1", 0))
        refused_port = closed.getsockname()[1]
        closed.close()

        selector = pymysql.EndpointSelector(
            [("127.0.0.1", refused_port), (server.host, server.port)]
        )
        conn = self.connect(selector)
        self.addCleanup(lambda: conn.open and conn.close())

        self.assertEqual(conn.host, server.host)
        self.assertEqual(conn.port, server.port)
        self.assertEqual(server.accepts, 1)

    def test_failover_on_partial_greeting_timeout(self):
        partial = FakeMySQLServer(behavior="partial")
        good = FakeMySQLServer()
        self.addCleanup(partial.close)
        self.addCleanup(good.close)
        selector = pymysql.EndpointSelector(
            [(partial.host, partial.port), (good.host, good.port)]
        )

        started = time.monotonic()
        conn = self.connect(selector)
        self.addCleanup(lambda: conn.open and conn.close())

        self.assertEqual(conn.port, good.port)
        self.assertLess(time.monotonic() - started, 5)

    def test_trickled_greeting_cannot_extend_the_deadline(self):
        trickle = FakeMySQLServer(behavior="trickle", trickle_interval=0.05)
        good = FakeMySQLServer()
        self.addCleanup(trickle.close)
        self.addCleanup(good.close)
        selector = pymysql.EndpointSelector(
            [(trickle.host, trickle.port), (good.host, good.port)]
        )

        started = time.monotonic()
        conn = self.connect(selector, connect_timeout=5, read_timeout=0.6)
        self.addCleanup(lambda: conn.open and conn.close())
        elapsed = time.monotonic() - started

        self.assertEqual(conn.port, good.port)
        self.assertLess(elapsed, 2)

    def test_slow_dial_is_subtracted_from_the_greeting_deadline(self):
        trickle = FakeMySQLServer(behavior="trickle", trickle_interval=0.05)
        good = FakeMySQLServer()
        self.addCleanup(trickle.close)
        self.addCleanup(good.close)
        selector = pymysql.EndpointSelector(
            [(trickle.host, trickle.port), (good.host, good.port)]
        )
        original_dial = pymysql.connections.Connection._create_tcp_socket

        def slow_dial(conn, host, port, timeout, deadline=None):
            if port == trickle.port:
                time.sleep(0.7)
            return original_dial(conn, host, port, timeout, deadline=deadline)

        started = time.monotonic()
        with mock.patch.object(
            pymysql.connections.Connection,
            "_create_tcp_socket",
            new=slow_dial,
        ):
            conn = self.connect(selector, connect_timeout=5, read_timeout=1)
        self.addCleanup(lambda: conn.open and conn.close())
        elapsed = time.monotonic() - started

        self.assertEqual(conn.port, good.port)
        self.assertLess(elapsed, 1.8)

    def test_total_routing_budget_is_bounded(self):
        servers = [FakeMySQLServer(behavior="silent") for _ in range(3)]
        for server in servers:
            self.addCleanup(server.close)
        selector = pymysql.EndpointSelector(
            [(server.host, server.port) for server in servers]
        )

        started = time.monotonic()
        with self.assertRaises(pymysql.OperationalError) as caught:
            self.connect(selector, connect_timeout=3)
        elapsed = time.monotonic() - started

        self.assertGreaterEqual(elapsed, 2.5)
        self.assertLess(elapsed, 4.5)
        self.assertEqual(caught.exception.args[0], 2003)
        for server in servers:
            self.assertIn(f"{server.host}:{server.port}", caught.exception.args[1])

    def test_budget_expiry_is_distinct_from_all_endpoints_cooling(self):
        server = FakeMySQLServer()
        self.addCleanup(server.close)
        selector = pymysql.EndpointSelector([(server.host, server.port)])

        with self.assertRaises(pymysql.OperationalError) as caught:
            self.connect(selector, connect_timeout=1e-9)

        message = caught.exception.args[1]
        self.assertIn("deadline", message)
        self.assertNotIn("cooling down", message)
        self.assertEqual(server.accepts, 0)

    def test_all_down_cooldown_and_recovery(self):
        server = FakeMySQLServer(fail_first=1)
        self.addCleanup(server.close)
        clock = FakeClock()
        selector = pymysql.EndpointSelector(
            [(server.host, server.port)], cooldown=1.0, clock=clock
        )

        with self.assertRaises(pymysql.OperationalError):
            self.connect(selector, connect_timeout=2)
        self.assertEqual(server.accepts, 1)

        started = time.monotonic()
        with self.assertRaises(pymysql.OperationalError) as caught:
            self.connect(selector, connect_timeout=2)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIn("cooling down", caught.exception.args[1])
        self.assertEqual(server.accepts, 1)

        clock.value += 1.1
        conn = self.connect(selector, connect_timeout=2)
        self.addCleanup(lambda: conn.open and conn.close())
        self.assertEqual(server.accepts, 2)

    def test_no_failover_after_auth_error(self):
        rejecting = FakeMySQLServer(behavior="auth_error")
        good = FakeMySQLServer()
        self.addCleanup(rejecting.close)
        self.addCleanup(good.close)
        selector = pymysql.EndpointSelector(
            [(rejecting.host, rejecting.port), (good.host, good.port)]
        )

        with self.assertRaises(pymysql.OperationalError) as caught:
            self.connect(selector, connect_timeout=2)
        self.assertEqual(caught.exception.args[0], 1045)
        self.assertEqual(good.accepts, 0)

    def test_no_failover_after_greeting_error_packet(self):
        rejecting = FakeMySQLServer(behavior="greeting_error")
        good = FakeMySQLServer()
        self.addCleanup(rejecting.close)
        self.addCleanup(good.close)
        selector = pymysql.EndpointSelector(
            [(rejecting.host, rejecting.port), (good.host, good.port)]
        )

        with self.assertRaises(pymysql.OperationalError) as caught:
            self.connect(selector, connect_timeout=2)
        self.assertEqual(caught.exception.args[0], 1040)
        self.assertEqual(good.accepts, 0)

    def test_greeting_error_packet_with_transport_code_is_not_retried(self):
        for code in (2003, 2013):
            with self.subTest(code=code):
                rejecting = FakeMySQLServer(behavior="greeting_error", error_code=code)
                good = FakeMySQLServer()
                self.addCleanup(rejecting.close)
                self.addCleanup(good.close)
                selector = pymysql.EndpointSelector(
                    [(rejecting.host, rejecting.port), (good.host, good.port)]
                )

                with self.assertRaises(pymysql.OperationalError) as caught:
                    self.connect(selector, connect_timeout=2)
                self.assertEqual(caught.exception.args[0], code)
                self.assertEqual(good.accepts, 0)
                self.assertEqual(selector._cooldowns, {})

    def test_malformed_greeting_is_not_retried(self):
        malformed = FakeMySQLServer(behavior="malformed")
        good = FakeMySQLServer()
        self.addCleanup(malformed.close)
        self.addCleanup(good.close)
        selector = pymysql.EndpointSelector(
            [(malformed.host, malformed.port), (good.host, good.port)]
        )

        with self.assertRaises(struct.error):
            self.connect(selector, connect_timeout=2)
        self.assertEqual(good.accepts, 0)
        self.assertEqual(selector._cooldowns, {})

    def test_non_transport_dial_error_is_not_retried(self):
        server = FakeMySQLServer()
        self.addCleanup(server.close)
        selector = pymysql.EndpointSelector([(server.host, server.port)])

        patcher = mock.patch(
            "pymysql.connections.socket.getaddrinfo",
            side_effect=PermissionError("denied"),
        )
        with patcher, self.assertRaises(pymysql.OperationalError):
            self.connect(selector, connect_timeout=2)

        self.assertEqual(selector._cooldowns, {})
        self.assertEqual(server.accepts, 0)

    def test_cancellation_is_not_marked_as_endpoint_failure(self):
        server = FakeMySQLServer()
        self.addCleanup(server.close)
        selector = pymysql.EndpointSelector([(server.host, server.port)])

        patcher = mock.patch(
            "pymysql.connections.socket.getaddrinfo",
            side_effect=KeyboardInterrupt,
        )
        with patcher, self.assertRaises(KeyboardInterrupt):
            self.connect(selector, connect_timeout=2)

        self.assertEqual(selector._cooldowns, {})
        self.assertEqual(server.accepts, 0)

    def test_caller_supplied_socket_ignores_selector(self):
        supplied = FakeMySQLServer()
        other = FakeMySQLServer()
        self.addCleanup(supplied.close)
        self.addCleanup(other.close)
        selector = pymysql.EndpointSelector([(other.host, other.port)])

        conn = pymysql.connect(
            endpoints=selector,
            user="test-user",
            password="test-pass",
            defer_connect=True,
        )
        self.addCleanup(lambda: conn.open and conn.close())
        sock = socket.create_connection((supplied.host, supplied.port), 5)
        conn.connect(sock)

        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
        self.assertEqual(supplied.accepts, 1)
        self.assertEqual(other.accepts, 0)


class MultiAddressDialTest(unittest.TestCase):
    def test_address_attempts_are_bounded_by_the_candidate_deadline(self):
        attempts = []

        class SlowSocket:
            def __init__(self, family, socktype, proto):
                self.timeout = None

            def settimeout(self, value):
                self.timeout = value

            def bind(self, address):
                pass

            def connect(self, address):
                attempts.append(address)
                time.sleep(self.timeout)
                raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")

            def close(self):
                pass

        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 3306)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.2", 3306)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.3", 3306)),
        ]
        conn = pymysql.connections.Connection(user="u", defer_connect=True)
        deadline = time.monotonic() + 0.25

        started = time.monotonic()
        with (
            mock.patch(
                "pymysql.connections.socket.getaddrinfo", return_value=addresses
            ),
            mock.patch("pymysql.connections.socket.socket", SlowSocket),
            self.assertRaises(ConnectionRefusedError),
        ):
            conn._create_tcp_socket_before("db.example", 3306, 1.0, deadline)
        elapsed = time.monotonic() - started

        self.assertGreaterEqual(len(attempts), 1)
        self.assertLess(len(attempts), len(addresses))
        self.assertLess(elapsed, 0.8)


if __name__ == "__main__":
    unittest.main()
