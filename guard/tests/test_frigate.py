import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from k3cam_guard.frigate import ExportError, Frigate  # noqa: E402

CLIP = b"\x00\x00\x00\x18ftypmp42" + b"x" * 5000


class Stub:
    """Scripted Frigate API: start response, a list of poll responses, the file, delete."""

    def __init__(self):
        self.start = (200, {"success": True, "message": "Starting export of recording.", "export_id": "bedroom_abc"})
        self.polls = [(200, {"id": "bedroom_abc", "in_progress": False,
                             "video_path": "/media/frigate/exports/bedroom_abc.mp4"})]
        self.file_status = 200
        self.requests = []          # (method, path, body)


def make_handler(stub):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = json.dumps(body).encode() if ctype == "application/json" else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _record(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            stub.requests.append((self.command, self.path, body, self.headers.get("Content-Type")))

        def do_POST(self):
            self._record()
            self._send(*stub.start)

        def do_GET(self):
            self._record()
            if self.path.startswith("/api/exports/"):
                code, body = stub.polls.pop(0) if len(stub.polls) > 1 else stub.polls[0]
                self._send(code, body)
            elif self.path == "/exports/bedroom_abc.mp4" and stub.file_status == 200:
                self._send(200, CLIP, "video/mp4")
            elif self.path == "/exports/bedroom_abc.mp4" and stub.file_status == "short":
                self.send_response(200)
                self.send_header("Content-Length", str(len(CLIP) * 2))
                self.end_headers()
                self.wfile.write(CLIP)
                self.close_connection = True
            else:
                self._send(404, {"success": False})

        def do_DELETE(self):
            self._record()
            self._send(200, {"success": True, "message": "Successfully deleted export."})

    return Handler


class FrigateTest(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.stub))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "exports")
        self.frigate = Frigate("http://127.0.0.1:%d/" % self.server.server_port,
                               timeout=5, poll_interval=0, max_wait=5, max_404=3, sleep=lambda s: None)

    def methods(self):
        return [(m, p) for m, p, _, _ in self.stub.requests]

    def run_export(self):
        return self.frigate.export_to("bedroom", 1000, 12400, self.root, "2026-11-09_120000_ev1", name="k3cam ev1")

    def assert_nothing_left(self):
        self.assertEqual(os.listdir(self.root) if os.path.isdir(self.root) else [], [])

    def test_happy_path_saves_file_and_deletes_export(self):
        self.stub.polls = [(404, {}), (404, {}),
                           (200, {"id": "bedroom_abc", "in_progress": True, "video_path": "/media/frigate/exports/bedroom_abc.mp4"}),
                           (200, {"id": "bedroom_abc", "in_progress": False, "video_path": "/media/frigate/exports/bedroom_abc.mp4"})]
        dest = self.run_export()
        self.assertEqual(dest, os.path.join(self.root, "2026-11-09_120000_ev1", "bedroom_abc.mp4"))
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), CLIP)
        self.assertEqual(sorted(os.listdir(self.root)), ["2026-11-09_120000_ev1"])
        self.assertEqual(self.methods(), [
            ("POST", "/api/export/bedroom/start/1000/end/12400"),
            ("GET", "/api/exports/bedroom_abc"), ("GET", "/api/exports/bedroom_abc"),
            ("GET", "/api/exports/bedroom_abc"), ("GET", "/api/exports/bedroom_abc"),
            ("GET", "/exports/bedroom_abc.mp4"),
            ("DELETE", "/api/export/bedroom_abc"),
        ])
        _, _, body, ctype = self.stub.requests[0]
        self.assertEqual(json.loads(body), {"name": "k3cam ev1"})
        self.assertEqual(ctype, "application/json")

    def test_start_body_without_name_is_empty_object(self):
        self.frigate.start_export("bedroom", 1, 2)
        self.assertEqual(json.loads(self.stub.requests[0][2]), {})

    def test_no_recordings_400(self):
        self.stub.start = (400, {"success": False, "message": "No recordings found for time range"})
        with self.assertRaisesRegex(ExportError, "no recordings"):
            self.run_export()
        self.assertEqual(self.methods(), [("POST", "/api/export/bedroom/start/1000/end/12400")])
        self.assert_nothing_left()

    def test_persistent_404_fails_without_download(self):
        self.stub.polls = [(404, {})]
        with self.assertRaisesRegex(ExportError, "vanished"):
            self.run_export()
        self.assertEqual([m for m, _ in self.methods()], ["POST", "GET", "GET", "GET"])
        self.assert_nothing_left()

    def test_still_running_times_out(self):
        clock = iter(range(100))
        self.frigate._clock = lambda: next(clock)
        self.stub.polls = [(200, {"id": "bedroom_abc", "in_progress": True})]
        with self.assertRaisesRegex(ExportError, "timed out"):
            self.run_export()
        self.assertNotIn("DELETE", [m for m, _ in self.methods()])

    def test_failed_download_leaves_no_part_and_keeps_frigate_export(self):
        self.stub.file_status = 404
        with self.assertRaisesRegex(ExportError, "download failed"):
            self.run_export()
        self.assert_nothing_left()
        self.assertNotIn("DELETE", [m for m, _ in self.methods()])

    def test_truncated_download_leaves_no_part(self):
        self.stub.file_status = "short"
        with self.assertRaisesRegex(ExportError, "download failed"):
            self.run_export()
        self.assert_nothing_left()
        self.assertNotIn("DELETE", [m for m, _ in self.methods()])


if __name__ == "__main__":
    unittest.main()
