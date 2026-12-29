import os
import socket
import tempfile
import unittest
from unittest.mock import patch

from pilot.service import ready


class Service(unittest.TestCase):
    def test_without_systemd(self):
        with patch.dict(os.environ, {"NOTIFY_SOCKET": ""}):
            ready()

    def test_ready_datagram(self):
        with tempfile.TemporaryDirectory() as d:
            address = d + "/notify.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
                listener.bind(address)
                listener.settimeout(1)
                with patch.dict(os.environ, {"NOTIFY_SOCKET": address}):
                    ready()
                self.assertEqual(listener.recv(64), b"READY=1")
