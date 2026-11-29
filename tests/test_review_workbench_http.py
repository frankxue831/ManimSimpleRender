import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest

from scene_production.review_workbench_http import FileAsset, make_server


class ReviewCase:
    def __init__(self, root):
        self.root = root
        self.video = root / "file-backed.mp4"
        self.video.write_bytes(b"abcdefghij")
        file_asset, _ = FileAsset.from_file(self.video, "video/mp4", limit=1024 * 1024)
        self.large_video = root / "large-backed.mp4"
        self.large_payload = b"0123456789abcdef" * (80 * 1024)  # 1.28 MiB (> 1 MiB inline limit)
        self.large_video.write_bytes(self.large_payload)
        large_asset, _ = FileAsset.from_file(self.large_video, "video/mp4", limit=4 * 1024 * 1024)
        self.assets = {
            "/media/baseline.mp4": (b"0123456789", "video/mp4"),
            "/media/file.mp4": file_asset,
            "/media/large.mp4": large_asset,
        }
        self.payload = {"token": "test-token", "latest": None}
        self.review = root / "review.json"

    def snapshot_payload(self):
        return dict(self.payload)

    def save(self, assessment):
        if not assessment.get("decision"):
            raise ValueError("a decision is required")
        with self.review.open("x", encoding="utf-8") as handle:
            json.dump(assessment, handle)
        self.payload["latest"] = assessment["decision"]
        return {"review": str(self.review), "decision": assessment["decision"], "sha256": "a" * 64}


class ReviewWorkbenchHTTPTests(unittest.TestCase):
    def setUp(self):
        self.case = ReviewCase(Path(self.enterContext(tempfile.TemporaryDirectory())))
        try:
            server = make_server(self.case)
        except PermissionError as exc:
            self.skipTest(f"Loopback sockets unavailable: {exc}")
        self.server = self.enterContext(server)
        self.host, self.port = self.server.server_address
        self.authority = f"{self.host}:{self.port}"
        self.headers = {
            "Origin": f"http://{self.authority}",
            "X-Review-Token": "test-token",
            "Content-Type": "application/json",
        }
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def request(self, method, route, *, body=None, headers=None):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=3)
        try:
            connection.request(method, route, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_local_case_and_allowlisted_assets(self):
        self.assertEqual(self.host, "127.0.0.1")
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b"<!doctype html>", body.lower())
        status, headers, body = self.request("GET", "/case.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"token": "test-token", "latest": None})
        self.assertEqual(headers["Cache-Control"], "no-store")
        route = "/media/baseline.mp4"
        status, headers, body = self.request("HEAD", route)
        self.assertEqual((status, headers["Content-Length"], body), (200, "10", b""))
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(self.request("GET", route)[2], b"0123456789")
        for unknown in ("/media/selected%20video.mp4", "/media/../review.json", "/review.json"):
            with self.subTest(unknown=unknown):
                self.assertEqual(self.request("GET", unknown)[0], 404)
        self.assertEqual(
            self.request("GET", "/case.json", headers={"Host": "example.test"})[0], 403
        )

    def test_media_ranges_support_native_seeking(self):
        for route, expected_full in (
            ("/media/baseline.mp4", b"0123456789"),
            ("/media/file.mp4", b"abcdefghij"),
        ):
            with self.subTest(route=route):
                for requested, content_range, sl in (
                    ("bytes=2-5", "bytes 2-5/10", slice(2, 6)),
                    ("bytes=7-", "bytes 7-9/10", slice(7, 10)),
                    ("bytes=-2", "bytes 8-9/10", slice(8, 10)),
                    ("bytes=8-99", "bytes 8-9/10", slice(8, 10)),
                ):
                    status, headers, body = self.request("GET", route, headers={"Range": requested})
                    self.assertEqual(
                        (status, headers["Content-Range"], body),
                        (206, content_range, expected_full[sl]),
                    )
                for invalid in ("bytes=10-", "bytes=1-0", "bytes=-0", "bytes=0-1,3-4", "bytes=-"):
                    status, headers, _ = self.request("GET", route, headers={"Range": invalid})
                    self.assertEqual((status, headers["Content-Range"]), (416, "bytes */10"))

    def test_large_file_asset_streams_and_detects_disk_mutation(self):
        status, headers, body = self.request("HEAD", "/media/large.mp4")
        self.assertEqual(
            (status, headers["Content-Length"], body),
            (200, str(len(self.case.large_payload)), b""),
        )
        status, _, body = self.request("GET", "/media/large.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.case.large_payload)

        # Mutating file-backed video causes 409 on both HEAD and ranged GET
        self.case.video.write_bytes(b"MUTATED-BYTES")
        self.assertEqual(self.request("HEAD", "/media/file.mp4")[0], 409)
        self.assertEqual(
            self.request("GET", "/media/file.mp4", headers={"Range": "bytes=0-3"})[0], 409
        )

        # Replacing with a symlink also causes 409
        if hasattr(os, "symlink"):
            target = self.case.root / "other.mp4"
            target.write_bytes(b"abcdefghij")
            self.case.video.unlink()
            self.case.video.symlink_to(target)
            self.assertEqual(self.request("GET", "/media/file.mp4")[0], 409)

    def test_save_requires_same_origin_host_and_session_token(self):
        body = b'{"decision":"needs_review"}'
        for override in (
            {"Origin": "http://example.test"},
            {"Host": "example.test"},
            {"X-Review-Token": "wrong-token"},
            {"Origin": ""},
        ):
            with self.subTest(override=override):
                self.assertEqual(
                    self.request("POST", "/review", body=body, headers=self.headers | override)[0],
                    403,
                )
                self.assertFalse(self.case.review.exists())

    def test_save_validates_payload_and_rejects_exclusive_record_conflict(self):
        for body in (b"{", b"[]", b"{}", b'{"decision":"one","decision":"two"}'):
            with self.subTest(body=body):
                self.assertEqual(
                    self.request("POST", "/review", body=body, headers=self.headers)[0], 400
                )
                self.assertFalse(self.case.review.exists())
        self.assertEqual(
            self.request(
                "POST", "/review", body=b"", headers=self.headers | {"Content-Length": "99999999"}
            )[0],
            413,
        )
        body = b'{"decision":"changes_requested"}'
        status, _, result = self.request("POST", "/review", body=body, headers=self.headers)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(result)["decision"], "changes_requested")
        self.assertEqual(
            json.loads(self.case.review.read_bytes()), {"decision": "changes_requested"}
        )
        # /case.json reflects updated state live
        status, _, refreshed = self.request("GET", "/case.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(refreshed)["latest"], "changes_requested")

        status, _, _ = self.request(
            "POST", "/review", body=b'{"decision":"approved"}', headers=self.headers
        )
        self.assertEqual(status, 409)
        self.assertEqual(
            json.loads(self.case.review.read_bytes()), {"decision": "changes_requested"}
        )


if __name__ == "__main__":
    unittest.main()
