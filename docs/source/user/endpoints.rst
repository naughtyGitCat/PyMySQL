Multiple equivalent endpoints
=============================

PyMySQL can open a new physical connection against a fixed list of equivalent
MySQL or OceanBase servers.  The feature is opt-in: without ``endpoints`` the
usual ``host``/``port`` or ``unix_socket`` behavior is unchanged.

Create a reusable :class:`pymysql.EndpointSelector` and pass it with the
``endpoints`` keyword argument::

    import pymysql

    endpoints = pymysql.EndpointSelector(
        [
            ("db-a.example", 3306),
            ("db-b.example", 3306),
            "[2001:db8::10]:3306",
        ]
    )

    connection = pymysql.connect(
        endpoints=endpoints,
        user="app",
        password="test pass placeholder",
        database="appdb",
    )

The selector contains the complete candidate set.  It is never extended by
discovery.  The base ``host`` and ``port`` are ignored when ``endpoints`` is
given, and combining ``endpoints`` with ``unix_socket`` is rejected.  Every
item must be a ``(host, port)`` pair or a ``"host:port"`` string with an
explicit port in 1..65535.  IPv6 string items must use brackets.  Duplicate
canonical host/port pairs are rejected.

Selection strategies
--------------------

Pass the keyword-only ``strategy`` argument to choose how a new physical
connection picks its first candidate.  The accepted values are
``"round-robin"`` (the default, so existing code is unchanged) and
``"failover"``.  Matching is case-insensitive, and ``"RoundRobin"`` is
accepted as ``"roundrobin"``; no other spellings are recognized.  The
selector rejects unsupported strings with ``ValueError`` and non-string
values with ``TypeError``.

Round-robin (default)::

    endpoints = pymysql.EndpointSelector(
        [("db-a.example", 3306), ("db-b.example", 3306)]
    )

Each new physical connection starts at the next endpoint in rotation, so
successive connections spread across the list.

Failover::

    endpoints = pymysql.EndpointSelector(
        [("primary.example", 3306), ("standby.example", 3306)],
        strategy="failover",
    )

Every new physical connection tries the configured list in priority order,
starting again from the first endpoint each time.  The first non-cooling
endpoint that accepts a connection wins, so as long as the primary accepts new
connections it receives all of them.  The list is the complete, explicitly
ordered set of equivalent servers; there is no discovery, health checking or
weighting.  Failover does not rotate a cursor.

Behavior
--------

- With ``round-robin`` each new physical connection starts at the next
  endpoint, and with ``failover`` it starts again at the first configured
  endpoint.  Either way, selection happens only on a new physical connection;
  statements on an established connection never move, so a transaction stays
  on the server where it began.
- If dialing or waiting for the initial server greeting fails with a
  connection refused, timeout, EOF, reset or DNS error, the next endpoint is
  tried.  Each candidate is attempted at most once, in candidate order.
- An endpoint that just failed is skipped for about one second.  Skipping is
  purely local and does no network I/O.  The endpoint becomes eligible again
  automatically; there are no background probes and no forced disconnections
  of existing connections.  With ``failover``, once the preferred endpoint's
  cooldown expires the next new connection tries it again ("failback").  That
  failback never preempts or migrates an existing session and never replays a
  statement.
- Dialing plus the initial greeting is limited to 2 seconds per candidate and
  5 seconds per connection attempt.  A smaller ``connect_timeout`` or
  ``read_timeout`` caps those limits further.  Dialing time is subtracted from
  the candidate's greeting budget, and the greeting read uses one cumulative
  deadline rather than a fresh timeout for every socket read, so a server that
  trickles the greeting cannot extend it.
- Once a valid greeting is accepted, TLS, authentication, database selection
  and initialization errors are not retried against another endpoint.  No
  query, statement or transaction is replayed.
- TLS verification uses the selected endpoint's host name.  Explicit SSL and
  trust settings are not relaxed.
- When ``ping(reconnect=True)`` needs to open a new physical connection, it
  uses the selected strategy.  It is the only built-in reconnect path;
  queries are not automatically reconnected.
- A selector may be shared by many connections and threads.  Its rotation
  cursor and cooldown state live in the object; there is no global registry.

Python's DNS lookup is blocking and is performed by the operating system.  It
is not bounded or cancelled by the driver, so a slow resolver can delay a
connection attempt beyond the routing limits above.  After resolution, resolved
addresses are dialed in turn; each address only gets the time remaining before
the candidate deadline, so a host name with several addresses does not multiply
the dial timeout.

Verifying against real servers
------------------------------

The repository's endpoint tests use local fake servers and run offline.  To
check a real deployment, provide the usual connection settings through
environment variables and run::

    PYMYSQL_TEST_ENDPOINTS="db-a.example:3306,db-b.example:3306" \
    PYMYSQL_TEST_USER=app \
    PYMYSQL_TEST_PASSWORD="test pass placeholder" \
    PYMYSQL_TEST_DATABASE=appdb \
    pytest -v pymysql/tests/test_endpoints_live.py

``PYMYSQL_TEST_CONNECT_TIMEOUT`` may also be set.  The live test only runs
``SELECT 1`` and does not modify data.
