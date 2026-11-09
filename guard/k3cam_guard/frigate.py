"""Frigate 0.17 export API (stdlib urllib): start, poll, download, delete."""
import http.client
import json
import logging
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)


class ExportError(Exception):
    pass


class Frigate:
    def __init__(self, base_url="http://frigate:5000", timeout=60, poll_interval=5.0,
                 max_wait=1800.0, max_404=6, sleep=time.sleep, clock=time.monotonic):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout              # per socket operation, also while streaming the file
        self.poll_interval = poll_interval
        self.max_wait = max_wait            # give up when the export is still running after this
        self.max_404 = max_404              # consecutive 404s while polling before the export counts as failed
        self._sleep = sleep
        self._clock = clock

    def _request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            e.close()               # only the status code is used
            raise

    def _json(self, method, path, body=None):
        with self._request(method, path, body) as resp:
            return json.loads(resp.read())

    def start_export(self, camera, start, end, name=None):
        """POST /api/export/<camera>/start/<start>/end/<end>; return the export id."""
        path = "/api/export/%s/start/%d/end/%d" % (urllib.parse.quote(camera, safe=""), start, end)
        body = {"name": name} if name else {}
        try:
            data = self._json("POST", path, body)
        except urllib.error.HTTPError as e:
            if e.code == 400:
                raise ExportError("no recordings in range") from None
            raise ExportError(f"export start failed: HTTP {e.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise ExportError(f"export start failed: {e}") from None
        if not isinstance(data, dict) or not data.get("success") or not data.get("export_id"):
            raise ExportError("export start refused")
        return str(data["export_id"])

    def wait_export(self, export_id):
        """Poll GET /api/exports/<id> until in_progress is false; return its video_path.

        Frigate deletes the record of an export whose ffmpeg run failed, so a short run of
        404s (record not written yet) is tolerated and a persistent 404 is a failure.
        """
        path = "/api/exports/" + urllib.parse.quote(export_id, safe="")
        deadline = self._clock() + self.max_wait
        misses = 0
        while True:
            try:
                data = self._json("GET", path)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise ExportError(f"export poll failed: HTTP {e.code}") from None
                misses += 1
                if misses >= self.max_404:
                    raise ExportError("export vanished (failed in Frigate)") from None
                data = None
            except (OSError, ValueError, http.client.HTTPException) as e:
                raise ExportError(f"export poll failed: {e}") from None
            if data is not None:
                misses = 0
                if not isinstance(data, dict):
                    raise ExportError("bad export record")
                if not data.get("in_progress"):
                    video_path = data.get("video_path")
                    if not isinstance(video_path, str) or not os.path.basename(video_path):
                        raise ExportError("export has no video_path")
                    return video_path
            if self._clock() >= deadline:
                raise ExportError("export timed out")
            self._sleep(self.poll_interval)

    def download(self, video_path, root, dir_name):
        """Stream GET /exports/<basename> to <root>/.<dir_name>.part, then move it to
        <root>/<dir_name>/<basename>. Return the final path; nothing is left behind on failure."""
        filename = os.path.basename(video_path)
        os.makedirs(root, exist_ok=True)
        part = os.path.join(root, "." + dir_name + ".part")
        try:
            with self._request("GET", "/exports/" + urllib.parse.quote(filename)) as resp, \
                    open(part, "wb") as f:
                shutil.copyfileobj(resp, f, 1 << 20)
                expected = resp.headers.get("Content-Length")
                if expected is not None and f.tell() != int(expected):
                    raise ExportError(f"download failed: got {f.tell()} of {expected} bytes")
                f.flush()
                os.fsync(f.fileno())
            dest_dir = os.path.join(root, dir_name)
            os.makedirs(dest_dir, exist_ok=True)
            dest = os.path.join(dest_dir, filename)
            os.replace(part, dest)
            return dest
        except urllib.error.HTTPError as e:
            raise ExportError(f"download failed: HTTP {e.code}") from None
        except (OSError, http.client.HTTPException) as e:
            raise ExportError(f"download failed: {e!r}") from None
        finally:
            if os.path.exists(part):
                os.unlink(part)

    def delete_export(self, export_id):
        """DELETE /api/export/<id> so exports do not pile up in Frigate's media folder."""
        try:
            self._json("DELETE", "/api/export/" + urllib.parse.quote(export_id, safe=""))
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise ExportError(f"export delete failed: {e}") from None

    def export_to(self, camera, start, end, root, dir_name, name=None):
        """Whole flow. The Frigate export is deleted only after a successful download, so a
        failed download leaves the clip in Frigate (it outlives the 3 h recording window)."""
        export_id = self.start_export(camera, start, end, name)
        video_path = self.wait_export(export_id)
        dest = self.download(video_path, root, dir_name)
        try:
            self.delete_export(export_id)
        except ExportError as e:
            log.warning("clip saved but Frigate export %s not deleted: %s", export_id, e)
        return dest
