"""Requests to a server that is slow, stops answering or can't be reached."""
import io
import socket
import threading
import time
import unittest
from unittest.mock import patch

import requests

from driver import ICloudAdapter


class Server:
    """Accepts one connection at a time and handles it with *handle*(connection)."""

    def __init__(self, handle):
        self.handle = handle
        self.closing = threading.Event()
        self.socket = socket.socket()
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen()
        self.url = "http://127.0.0.1:%s/" % self.socket.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            with connection:
                try:
                    self.handle(connection)
                except OSError:
                    pass

    def close(self):
        self.closing.set()
        self.socket.shutdown(socket.SHUT_RDWR)
        self.socket.close()
        self.thread.join(5)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.adapter = ICloudAdapter()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.mount("http://", self.adapter)
        self.addCleanup(self.session.close)

    def serve(self, handle):
        server = Server(handle)
        self.addCleanup(server.close)
        self.server = server
        return server.url

    def test_request_without_an_answer_fails(self):
        self.adapter.TIMEOUT = (5, 0.2)
        url = self.serve(lambda connection: self.server.closing.wait(10))
        with self.assertRaises(requests.exceptions.Timeout):
            self.session.get(url)

    def test_download_that_stops_fails(self):
        self.adapter.TIMEOUT = (5, 0.2)

        def stop_halfway(connection):
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nhalf")
            self.server.closing.wait(10)

        with self.session.get(self.serve(stop_halfway), stream=True) as response:
            with self.assertRaises(requests.exceptions.ConnectionError):
                list(response.iter_content(1024))

    def receive_upload(self, pause, received):
        """Return a handler that reads a request with a pause after every 256 KB, and answers."""
        def handle(connection):
            while b"\r\n\r\n" not in received:
                received.extend(connection.recv(65536))
            head, _, body = bytes(received).partition(b"\r\n\r\n")
            received[:] = body
            length = int(head.lower().split(b"content-length:")[1].split(b"\r\n")[0])
            read = 0
            while len(received) < length:
                received.extend(connection.recv(65536))
                if len(received) - read >= 256 * 1024:
                    read = len(received)
                    time.sleep(pause)
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        return handle

    def test_upload_may_take_longer_than_the_timeout(self):
        self.adapter.UPLOAD_TIMEOUT = (1, 5)
        content = bytes(range(256)) * 4096 * 16  # 16 MB
        received = bytearray()
        started = time.monotonic()
        response = self.session.post(
            self.serve(self.receive_upload(0.03, received)), files={"a.bin": ("a.bin", content)}
        )
        self.assertGreater(time.monotonic() - started, 1.5)
        self.assertEqual(response.status_code, 200)
        self.assertIn(content, received)

    def test_upload_that_stops_fails(self):
        self.adapter.UPLOAD_TIMEOUT = (0.3, 5)
        url = self.serve(lambda connection: self.server.closing.wait(10))
        started = time.monotonic()
        with self.assertRaises(requests.exceptions.ConnectionError):
            self.session.post(url, files={"a.bin": ("a.bin", bytes(16 * 1024 * 1024))})
        self.assertLess(time.monotonic() - started, 4)

    def test_redirected_upload_is_sent_whole_again(self):
        bodies = []

        def send(_adapter, request, **_kwargs):
            bodies.append(request.body.read())
            response = requests.Response()
            response.status_code = 200 if len(bodies) > 1 else 307
            response.headers["Location"] = "http://icloud.invalid/other"
            response.url, response.request, response.raw = request.url, request, io.BytesIO()
            return response

        with patch("requests.adapters.HTTPAdapter.send", send):
            self.session.post("http://icloud.invalid/", files={"a": ("a", b"contents")})
        self.assertEqual(len(bodies), 2)
        self.assertIn(b"contents", bodies[0])
        self.assertEqual(bodies[0], bodies[1])


class RetryTests(unittest.TestCase):
    """iCloud now and then answers a request with 503 and RETRY, which has nothing to do with how many there were."""

    def send(self, *answers, path="/"):
        """Upload something, with these answers as (status, text); return the last one, the bodies sent and the waits."""
        answers, bodies = list(answers), []

        def send(_adapter, request, **_kwargs):
            bodies.append(request.body.read())
            response = requests.Response()
            response.status_code, text = answers.pop(0)
            response.url, response.request, response.raw = request.url, request, io.BytesIO(text.encode())
            return response

        session = requests.Session()
        session.trust_env = False
        session.mount("http://", ICloudAdapter())
        with patch("requests.adapters.HTTPAdapter.send", send), patch("driver.time.sleep") as sleep:
            response = session.post("http://icloud.invalid" + path, files={"a": ("a", b"contents")})
        return response, bodies, [call.args[0] for call in sleep.call_args_list]

    @staticmethod
    def hiccup(seconds=1):
        return 503, '{"errorReason": "RETRY", "errors": [{"retryAfterSeconds": %s, "errorCode": "RETRY"}]}' % seconds

    def test_sent_again(self):
        response, bodies, waits = self.send(self.hiccup(), self.hiccup(3), (200, "done"))
        self.assertEqual((response.status_code, response.text), (200, "done"))
        self.assertEqual(waits, [1, 3])
        self.assertIn(b"contents", bodies[0])
        self.assertEqual(bodies, [bodies[0]] * 3)

    def test_not_forever(self):
        response, bodies, _waits = self.send(*[self.hiccup()] * 3)
        self.assertEqual((response.status_code, response.json()["errorReason"], len(bodies)), (503, "RETRY", 3))

    def test_not_if_that_may_do_harm(self):
        """The engine looks first whether iCloud did it nonetheless."""
        for path in ("/renameItems?a=b", "/ws/com.apple.CloudDocs/update/documents"):
            response, bodies, waits = self.send(self.hiccup(), (200, "done"), path=path)
            self.assertEqual((response.status_code, len(bodies), waits), (503, 1, []))

    def test_throttled(self):
        for answer in (
            (503, "<html>busy</html>"), (503, '{"errorReason": "THROTTLED"}'), (503, "[]"), (429, self.hiccup()[1]),
            self.hiccup(600), self.hiccup("null"), (503, '{"errorReason": "RETRY", "errors": null}'),
        ):
            with self.subTest(answer=answer):
                response, bodies, waits = self.send(answer)
                self.assertEqual((response.status_code, response.text), answer)
                self.assertEqual((len(bodies), waits), (1, []))


class TimeoutTests(unittest.TestCase):
    """Which timeout a request gets, and what happens after it could not connect."""

    def setUp(self):
        self.adapter = ICloudAdapter()
        self.sent = []
        self.error = None
        patcher = patch("requests.adapters.HTTPAdapter.send", self.fake_send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_send(self, request, **kwargs):
        self.sent.append(kwargs["timeout"])
        if self.error:
            raise self.error
        return requests.Response()

    def send(self, url="https://icloud.invalid/x?y=1", timeout=None, **kwargs):
        return self.adapter.send(requests.Request("POST", url, **kwargs).prepare(), timeout=timeout)

    def test_defaults(self):
        self.send(json={})
        self.send(files={"a": ("a", b"contents")})
        self.send(json={}, timeout=5)
        self.assertEqual(self.sent, [ICloudAdapter.TIMEOUT, ICloudAdapter.UPLOAD_TIMEOUT, 5])

    def test_requests_fail_at_once_after_one_could_not_connect(self):
        self.error = requests.exceptions.ConnectTimeout()
        with self.assertRaises(requests.exceptions.ConnectTimeout):
            self.send()
        self.error = None
        with self.assertRaises(requests.exceptions.ConnectTimeout):
            self.send()
        self.assertEqual(len(self.sent), 1)
        self.send("https://other.invalid/x")
        self.adapter.unreachable["icloud.invalid"] -= ICloudAdapter.UNREACHABLE_SECONDS
        self.send()
        self.send()
        self.assertEqual(len(self.sent), 4)

    def test_other_errors_do_not_hold_back_the_next_request(self):
        for self.error in (requests.exceptions.ReadTimeout(), requests.exceptions.ConnectionError()):
            with self.assertRaises(type(self.error)):
                self.send()
        self.error = None
        self.send()
        self.assertEqual(len(self.sent), 3)


if __name__ == "__main__":
    unittest.main()
