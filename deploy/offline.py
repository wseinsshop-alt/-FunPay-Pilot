"""Run all unit tests with an audit guard against accidental network connections."""

import os
import socket
import sys
import unittest
from pathlib import Path


def no_network(event, args):
    if event == "socket.getaddrinfo" or (
        event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6)
    ):
        raise AssertionError("Сетевой вызов в офлайн-проверке запрещён.")


def isolate():
    for key in list(os.environ):
        if key.startswith("PILOT_"):
            del os.environ[key]
    sys.addaudithook(no_network)


def main():
    isolate()
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    os.chdir(root)
    tests = unittest.defaultTestLoader.discover("tests")
    if tests.countTestCases() < 25:
        raise SystemExit("Неполный набор тестов.")
    result = unittest.TextTestRunner(verbosity=1).run(tests)
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
