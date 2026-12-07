import os
import unittest

import pymysql

_ENDPOINTS = os.environ.get("PYMYSQL_TEST_ENDPOINTS")
_USER = os.environ.get("PYMYSQL_TEST_USER")
_PASSWORD = os.environ.get("PYMYSQL_TEST_PASSWORD", "")
_DATABASE = os.environ.get("PYMYSQL_TEST_DATABASE") or None


@unittest.skipUnless(
    _ENDPOINTS and _USER, "set PYMYSQL_TEST_ENDPOINTS and PYMYSQL_TEST_USER"
)
class EndpointLiveTest(unittest.TestCase):
    def test_connect_and_select_one(self):
        selector = pymysql.EndpointSelector(_ENDPOINTS.split(","))
        conn = pymysql.connect(
            endpoints=selector,
            user=_USER,
            password=_PASSWORD,
            database=_DATABASE,
            connect_timeout=int(os.environ.get("PYMYSQL_TEST_CONNECT_TIMEOUT", "10")),
        )
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT 1")
                self.assertEqual(cursor.fetchone(), (1,))
        finally:
            if conn.open:
                conn.close()


if __name__ == "__main__":
    unittest.main()
