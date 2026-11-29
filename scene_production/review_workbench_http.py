"""Loopback HTTP transport for one local review workbench case."""

from dataclasses import dataclass
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import stat

from .editorial import MAX_REVIEW_BYTES
from .evidence_io import strict_json

_CHUNK_BYTES = 65536
_INLINE_SLICE_LIMIT = 1024 * 1024
_SHA_RE = re.compile(r"[0-9a-f]{64}\Z")


def _open_readonly_nofollow(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.open(path, flags)


@dataclass(frozen=True)
class FileAsset:
    """Stat-bound regular file served in bounded slices without full-RAM buffering."""

    path: Path
    mime: str
    size: int
    st_dev: int
    st_ino: int
    st_mtime_ns: int

    def matches(self, info):
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_dev == self.st_dev
            and info.st_ino == self.st_ino
            and info.st_size == self.size
            and info.st_mtime_ns == self.st_mtime_ns
        )

    @classmethod
    def from_file(cls, path, mime, *, limit, expected_sha256=None):
        candidate = Path(path)
        if candidate.is_symlink():
            raise ValueError("expected a regular, non-symlink file")
        if expected_sha256 is not None and (
            type(expected_sha256) is not str or _SHA_RE.fullmatch(expected_sha256) is None
        ):
            raise ValueError("invalid recorded SHA-256")
        try:
            fd = _open_readonly_nofollow(candidate)
        except OSError as exc:
            raise ValueError(f"expected a regular, non-symlink file: {candidate}") from exc
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("expected a regular, non-symlink file")
            size = before.st_size
            if not 0 <= size <= limit:
                raise ValueError("input exceeds byte limit")
            sha = hashlib.sha256()
            seen = 0
            while True:
                chunk = os.read(fd, min(_CHUNK_BYTES, limit - seen + 1))
                if not chunk:
                    break
                seen += len(chunk)
                if seen > limit:
                    raise ValueError("input exceeds byte limit during read")
                sha.update(chunk)
            after = os.fstat(fd)
            if (
                seen != size
                or after.st_dev != before.st_dev
                or after.st_ino != before.st_ino
                or after.st_size != before.st_size
                or after.st_mtime_ns != before.st_mtime_ns
            ):
                raise ValueError("input changed during read")
        finally:
            os.close(fd)
        resolved = candidate.resolve(strict=True)
        digest = sha.hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError("recorded artifact SHA-256 mismatch")
        asset = cls(
            path=resolved,
            mime=mime,
            size=size,
            st_dev=before.st_dev,
            st_ino=before.st_ino,
            st_mtime_ns=before.st_mtime_ns,
        )
        return asset, {"path": str(resolved), "size_bytes": size, "sha256": digest}


def _byte_range(header, size):
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", header)
    if not match or not size:
        raise ValueError("invalid byte range")
    first, last = match.groups()
    if not first:
        suffix = int(last)
        if suffix <= 0:
            raise ValueError("invalid suffix range")
        return max(0, size - suffix), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start > end:
        raise ValueError("invalid byte range")
    return start, end


def make_server(case, port=0):
    """Serve one case and the assets it explicitly registered on IPv4 loopback."""
    assets = dict(case.assets)
    html = files(__package__).joinpath("review_workbench.html").read_bytes()
    initial_payload = case.snapshot_payload() if hasattr(case, "snapshot_payload") else case.payload
    token = initial_payload["token"].encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, _format, *_args):
            pass

        def _headers(self, status, mime, length, **extra):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in extra.items():
                self.send_header(name, value)
            self.end_headers()

        def _body(self, status, mime, data, **extra):
            self._headers(status, mime, len(data), **extra)
            if self.command != "HEAD":
                self.wfile.write(data)

        def _json(self, status, data):
            self._body(status, "application/json", json.dumps(data, allow_nan=False).encode())

        def _error(self, status, message):
            self._json(status, {"error": message})

        def _serve_memory_asset(self, data, mime):
            size = len(data)
            status = 200
            extra = {"Accept-Ranges": "bytes"}
            if self.command == "GET" and (ranges := self.headers.get_all("Range")):
                try:
                    start, end = _byte_range(",".join(ranges), size)
                except ValueError:
                    extra["Content-Range"] = f"bytes */{size}"
                    self._headers(416, mime, 0, **extra)
                    return
                status = 206
                data = memoryview(data)[start : end + 1]
                extra["Content-Range"] = f"bytes {start}-{end}/{size}"
            try:
                self._body(status, mime, data, **extra)
            except (ConnectionError, TimeoutError):
                # Browsers may cancel one range request when seeking to another.
                pass

        def _serve_file_asset(self, asset):
            conflict = "Media file changed since the review workbench was loaded."
            try:
                fd = _open_readonly_nofollow(asset.path)
            except OSError:
                self._error(409, conflict)
                return
            try:
                if not asset.matches(os.fstat(fd)):
                    self._error(409, conflict)
                    return
                status = 200
                start, end = 0, asset.size - 1
                extra = {"Accept-Ranges": "bytes"}
                if self.command == "GET" and (ranges := self.headers.get_all("Range")):
                    try:
                        start, end = _byte_range(",".join(ranges), asset.size)
                    except ValueError:
                        extra["Content-Range"] = f"bytes */{asset.size}"
                        self._headers(416, asset.mime, 0, **extra)
                        return
                    status = 206
                    extra["Content-Range"] = f"bytes {start}-{end}/{asset.size}"
                length = 0 if asset.size == 0 else end - start + 1
                if self.command == "HEAD" or length == 0:
                    self._headers(status, asset.mime, length, **extra)
                    return
                os.lseek(fd, start, os.SEEK_SET)
                if length <= _INLINE_SLICE_LIMIT:
                    parts = []
                    remaining = length
                    while remaining:
                        chunk = os.read(fd, min(_CHUNK_BYTES, remaining))
                        if not chunk:
                            self._error(409, conflict)
                            return
                        parts.append(chunk)
                        remaining -= len(chunk)
                    if not asset.matches(os.fstat(fd)):
                        self._error(409, conflict)
                        return
                    try:
                        self._body(status, asset.mime, b"".join(parts), **extra)
                    except (ConnectionError, TimeoutError):
                        pass
                    return
                try:
                    self._headers(status, asset.mime, length, **extra)
                    remaining = length
                    while remaining:
                        chunk = os.read(fd, min(_CHUNK_BYTES, remaining))
                        if not chunk or not asset.matches(os.fstat(fd)):
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except (ConnectionError, TimeoutError):
                    pass
            except OSError:
                self.close_connection = True
            finally:
                os.close(fd)

        def _serve_asset(self, entry):
            if isinstance(entry, FileAsset):
                self._serve_file_asset(entry)
            else:
                data, mime = entry
                self._serve_memory_asset(data, mime)

        def do_GET(self):
            if self.headers.get_all("Host") != [authority]:
                self._error(403, "Open the advertised loopback workbench URL.")
            elif self.path == "/":
                policy = (
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; object-src 'none'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                )
                self._body(
                    200, "text/html; charset=utf-8", html, **{"Content-Security-Policy": policy}
                )
            elif self.path == "/case.json":
                payload = (
                    case.snapshot_payload() if hasattr(case, "snapshot_payload") else case.payload
                )
                self._json(200, payload)
            elif self.path in assets:
                self._serve_asset(assets[self.path])
            else:
                self._error(404, "Workbench route not found.")

        do_HEAD = do_GET

        def do_POST(self):
            if self.path != "/review":
                self._error(404, "Workbench route not found.")
                return
            tokens = self.headers.get_all("X-Review-Token", [])
            if (
                self.headers.get_all("Host") != [authority]
                or self.headers.get_all("Origin") != [f"http://{authority}"]
                or len(tokens) != 1
                or not hmac.compare_digest(tokens[0].encode("utf-8"), token)
            ):
                self._error(403, "Review save requires the current workbench session.")
                return
            if self.headers.get_content_type() != "application/json":
                self._error(415, "Review save requires JSON.")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (
                self.headers.get("Transfer-Encoding") is not None
                or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
            ):
                self._error(400, "Review save requires one valid Content-Length.")
                return
            length = int(lengths[0])
            if length > MAX_REVIEW_BYTES:
                self._error(413, "Review request exceeds the size limit.")
                return
            try:
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError("incomplete review request")
                data = strict_json(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("review request must be a JSON object")
                saved = case.save(data)
            except (FileExistsError, FileNotFoundError) as exc:
                self._error(409, str(exc))
            except (ValueError, RecursionError) as exc:
                self._error(400, str(exc))
            except OSError as exc:
                self._error(500, str(exc))
            else:
                self._json(201, saved)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    authority = f"127.0.0.1:{server.server_port}"
    return server
