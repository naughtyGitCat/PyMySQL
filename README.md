[![Documentation Status](https://readthedocs.org/projects/pymysql/badge/?version=latest)](https://pymysql.readthedocs.io/)
[![codecov](https://codecov.io/gh/PyMySQL/PyMySQL/branch/main/graph/badge.svg?token=ppEuaNXBW4)](https://codecov.io/gh/PyMySQL/PyMySQL)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/PyMySQL/PyMySQL)

# PyMySQL

This package contains a pure-Python MySQL and MariaDB client library, based on
[PEP 249](https://www.python.org/dev/peps/pep-0249/).

## Fork differences

This is the [naughtyGitCat/PyMySQL](https://github.com/naughtyGitCat/PyMySQL)
fork. It tracks the upstream project
[PyMySQL/PyMySQL](https://github.com/PyMySQL/PyMySQL) and adds one opt-in
feature that is not present in the corresponding upstream release.

### Multiple equivalent endpoints

An `EndpointSelector` lets `pymysql.connect()` use an explicit list of
interchangeable endpoints, such as two proxies for the same MySQL database or
OceanBase tenant with the same read/write access. Do not mix a writer and a
read-only replica in the same list. Without `endpoints`, existing `host`/`port`
and `unix_socket` behavior is unchanged.

To use `EndpointSelector`, install the fork from Git at a fixed commit.
`pip install PyMySQL` installs the upstream release from PyPI instead:

```sh
python3 -m pip install --force-reinstall \
  'PyMySQL @ git+https://github.com/naughtyGitCat/PyMySQL.git@c091cd8f79eea3978f382ec7121549714ef6c364'
```

The fork has the same package name and version as the corresponding PyPI
release. Use `--force-reinstall` when replacing an existing installation of that
version; you can omit it in a fresh virtual environment. The import remains
`import pymysql`.

``` python
import os

import pymysql

selector = pymysql.EndpointSelector(
    [("db-a.example", 3306), ("db-b.example", 3306)],
    strategy="failover",
)

connection = pymysql.connect(
    endpoints=selector,
    user="app",
    password=os.environ["MYSQL_PASSWORD"],
    database="appdb",
)
```

- `strategy="round-robin"` (the default): rotates the starting endpoint for
  each new physical connection.
- `strategy="failover"`: tries the endpoints in their configured priority
  order for every new physical connection. Both strategies skip endpoints in
  cooldown.

Only a transport failure while dialing or waiting for the initial server
greeting moves to the next endpoint. An explicit server error, TLS failure or
authentication failure is raised to the caller and is not retried elsewhere.
Selection happens only when a new physical connection is opened; existing
connections and their transactions are never moved or replayed. The selector
holds the rotation cursor and cooldown state and can be shared by many
connections. It is not a connection pool and does not discover servers or
check replication roles.

See [Multiple equivalent endpoints](docs/source/user/endpoints.rst) for the
full API and limits.

## Requirements

- Python -- one of the following:
  - [CPython](https://www.python.org/) : 3.9 and newer
  - [PyPy](https://pypy.org/) : Latest 3.x version
- MySQL Server -- one of the following:
  - [MySQL](https://www.mysql.com/) LTS versions
  - [MariaDB](https://mariadb.org/) LTS versions

## Installation

The upstream package is available on [PyPI](https://pypi.org/project/PyMySQL).
For `EndpointSelector`, use the [fork installation command](#multiple-equivalent-endpoints).

To install the upstream package:

    $ python3 -m pip install PyMySQL

To use "sha256_password" or "caching_sha2_password" for authenticate,
you need to install additional dependency:

    $ python3 -m pip install PyMySQL[rsa]

To use MariaDB's "ed25519" authentication method, you need to install
additional dependency:

    $ python3 -m pip install PyMySQL[ed25519]

## Documentation

Documentation is available online: <https://pymysql.readthedocs.io/>

For support, please refer to the
[StackOverflow](https://stackoverflow.com/questions/tagged/pymysql).

## Example

The following examples make use of a simple table

``` sql
CREATE TABLE `users` (
    `id` int(11) NOT NULL AUTO_INCREMENT,
    `email` varchar(255) COLLATE utf8_bin NOT NULL,
    `password` varchar(255) COLLATE utf8_bin NOT NULL,
    PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin
AUTO_INCREMENT=1 ;
```

``` python
import pymysql.cursors

# Connect to the database
connection = pymysql.connect(
    host="localhost",
    user="user",
    password="passwd",
    database="db",
    cursorclass=pymysql.cursors.DictCursor,
)

with connection:
    with connection.cursor() as cursor:
        # Create a new record
        sql = "INSERT INTO `users` (`email`, `password`) VALUES (%s, %s)"
        cursor.execute(sql, ("webmaster@python.org", "very-secret"))

    # connection is not autocommit by default. So you must commit to save
    # your changes.
    connection.commit()

    with connection.cursor() as cursor:
        # Read a single record
        sql = "SELECT `id`, `password` FROM `users` WHERE `email`=%s"
        cursor.execute(sql, ("webmaster@python.org",))
        result = cursor.fetchone()
        print(result)
```

This example will print:

``` python
{"password": "very-secret", "id": 1}
```

## Resources

- DB-API 2.0: <https://www.python.org/dev/peps/pep-0249/>
- MySQL Reference Manuals: <https://dev.mysql.com/doc/>
- Getting Help With MariaDB <https://mariadb.com/kb/en/getting-help-with-mariadb/>
- MySQL client/server protocol:
  <https://dev.mysql.com/doc/internals/en/client-server-protocol.html>
- "Connector" channel in MySQL Community Slack:
  <https://lefred.be/mysql-community-on-slack/>
- PyMySQL mailing list:
  <https://groups.google.com/forum/#!forum/pymysql-users>

## License

PyMySQL is released under the MIT License. See LICENSE for more
information.
