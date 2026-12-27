"""Media previews use the same scoped storage and authentication as downloads."""

import secrets
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException, Request
from starlette.requests import ClientDisconnect
from starlette.types import Message, Scope

from app import inline
from app.library import Library
from app.storage import Storage
from tests.test_api import FILES, ApiFixture

PREVIEW = "/api/preview"
AUDIO = b"fLaC" + bytes(range(21))
MP4 = b"\0\0\0\x14ftypisom\0\0\0\0mp42"
EBML = b"\x1aE\xdf\xa3"
JPEG = b"\xff\xd8\xff\xe0JFIF"


class PreviewTest(ApiFixture):
    def setUp(self):
        super().setUp()
        self.audit = self.enterContext(patch("app.inline.audit"))

    async def test_supported_signatures_and_response_headers(self):
        client = await self.client()
        await self.login(client)
        # These are container prefixes, not complete decodable media.
        examples = [
            ("png", "image/png", b"\x89PNG\r\n\x1a\n"),
            ("jpg jpeg jfif", "image/jpeg", JPEG),
            ("gif", "image/gif", b"GIF89a"),
            ("bmp", "image/bmp", b"BM" + bytes(24)),
            ("ico", "image/vnd.microsoft.icon", b"\0\0\1\0\1\0"),
            ("webp", "image/webp", b"RIFF\0\0\0\0WEBP"),
            ("avif", "image/avif", b"\0\0\0\x14ftypmif1\0\0\0\0avif"),
            ("mp3", "audio/mpeg", b"ID3\4\0\0"),
            ("wav", "audio/wav", b"RIFF\0\0\0\0WAVE"),
            ("ogg oga opus", "audio/ogg", b"OggS\0"),
            ("m4a", "audio/mp4", MP4),
            ("aac", "audio/aac", b"\xff\xf1\x50\x80"),
            ("flac", "audio/flac", AUDIO),
            ("weba", "audio/webm", EBML),
            ("mp4 m4v", "video/mp4", MP4),
            ("mov", "video/quicktime", b"\0\0\0\x08wide"),
            ("webm", "video/webm", EBML),
            ("ogv", "video/ogg", b"OggS\0"),
            ("mkv", "video/x-matroska", EBML),
        ]
        for extensions, mime, data in examples:
            for ext in extensions.split():
                with self.subTest(extension=ext):
                    name = "Café #1." + ext.upper()
                    (self.root / name).write_bytes(data)
                    response = await client.get(PREVIEW, params={"path": name})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content, data)
                    headers = response.headers
                    self.assertEqual(headers["content-type"], mime)
                    self.assertEqual(headers["content-length"], str(len(data)))
                    self.assertEqual(headers["accept-ranges"], "bytes")
                    self.assertEqual(headers["cache-control"], "no-store")
                    self.assertEqual(headers["x-content-type-options"], "nosniff")
                    self.assertEqual(
                        headers["cross-origin-resource-policy"], "same-origin"
                    )
                    self.assertEqual(
                        headers["content-disposition"],
                        "inline; filename*=UTF-8''Caf%C3%A9%20%231." + ext.upper(),
                    )

    async def test_active_unsupported_and_disguised_content_never_inline(self):
        client = await self.client()
        await self.login(client)
        for name, data in (
            ("script.svg", b"<svg/>"),
            ("doc.pdf", b"%PDF-1.4"),
            ("photo.heic", b"\0\0\0\x14ftypheic\0\0\0\0heic"),
            ("html.html", JPEG),
            ("no-extension", JPEG),
            ("fake.jpg", b"<html>unsafe</html>"),
            ("fake.mp4", b"<svg/>"),
            ("fake.m4a", b"<!--ftypisom--><html>unsafe</html>"),
            ("photo.mp4", b"\0\0\0\x14ftypheic\0\0\0\0mif1"),
            ("fake.avif", MP4),
            ("fake.webp", b"RIFF\0\0\0\0WAVE"),
            ("empty.mp3", b""),
        ):
            with self.subTest(name=name):
                (self.root / name).write_bytes(data)
                params = {"path": name}
                denied = await client.get(PREVIEW, params=params)
                self.assertEqual(denied.status_code, 415)
                self.assertNotIn("content-disposition", denied.headers)
                download = await client.get("/api/download", params=params)
                self.assertEqual(download.content, data)
                self.assertEqual(
                    download.headers["content-type"], "application/octet-stream"
                )
                self.assertTrue(
                    download.headers["content-disposition"].startswith("attachment;")
                )
        self.audit.assert_not_called()

    async def test_head_and_single_ranges(self):
        client = await self.client()
        await self.login(client)
        name = "audio.flac"
        (self.root / name).write_bytes(AUDIO)
        url = PREVIEW + "?path=" + name
        head = await client.head(url, headers={"Range": "bytes=0-1"})
        self.assertEqual(head.status_code, 200)
        self.assertEqual(head.content, b"")
        self.assertEqual(head.headers["content-length"], "25")
        self.assertNotIn("content-range", head.headers)
        self.audit.assert_not_called()
        with patch.object(Library, "record") as record:
            for value, start, stop in [
                ("bytes=0-1", 0, 2),
                ("bytes=7-7", 7, 8),
                ("bytes=7-", 7, 25),
                ("bytes=20-99", 20, 25),
                ("bytes=-8", 17, 25),
                ("BYTES=24-24", 24, 25),
            ]:
                with self.subTest(value=value):
                    response = await client.get(url, headers={"range": value})
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.content, AUDIO[start:stop])
                    self.assertEqual(
                        response.headers["content-range"],
                        f"bytes {start}-{stop - 1}/25",
                    )
                    self.assertEqual(
                        response.headers["content-length"], str(stop - start)
                    )
                    self.assertEqual(response.headers["content-type"], "audio/flac")
            record.assert_called_once()
        for value in ("bytes=-111", "bytes=0-"):
            response = await client.get(url, headers={"Range": value})
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, AUDIO)
        response = await client.get(
            url, headers={"Range": "bytes=1-2", "If-Range": '"old"'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, AUDIO)

    async def test_invalid_and_multiple_ranges_are_bounded(self):
        client = await self.client()
        await self.login(client)
        (self.root / "test.flac").write_bytes(AUDIO)
        url = PREVIEW + "?path=test.flac"
        for value in (
            "bytes=25-",
            "bytes=8-7",
            "bytes=-0",
            "bytes=-",
            "bytes=1-2,3-4",
            "bytes=1",
            "bytes=+1-3",
            "bytes=0-" + "9" * 5000,
            "records=1-2",
        ):
            with self.subTest(value=value[:32]):
                result = await client.get(url, headers={"range": value})
                self.assertEqual(result.status_code, 416)
                self.assertEqual(result.headers["content-range"], "bytes */25")
                self.assertEqual(result.headers["accept-ranges"], "bytes")
        duplicate = await client.get(
            url, headers=[("range", "bytes=0-1"), ("range", "bytes=2-3")]
        )
        self.assertEqual(duplicate.status_code, 416)
        self.audit.assert_not_called()

    async def test_read_only_scope_and_membership(self):
        app = self.make_locations()
        owner, member = await self.client(app), await self.client(app)
        for method in (member.head, member.get):
            self.assertEqual((await method(PREVIEW + "?path=a.jpg")).status_code, 401)
        await self.login(owner)
        (self.root / "Public").mkdir()
        (self.root / "Public/a.jpg").write_bytes(JPEG + b"folder")
        (self.root / "a.jpg").write_bytes(JPEG + b"private")
        (self.shares / "archive/a.jpg").write_bytes(JPEG + b"archive")
        (self.root / "Public/link.jpg").symlink_to(self.root / "a.jpg")
        credentials = {"username": "media", "password": secrets.token_urlsafe(24)}
        grants = [
            {"location": "local", "path": "Public", "writable": False},
            {"location": "archive", "path": "", "writable": False},
        ]
        response = await owner.post(
            "/api/admin/users", json={**credentials, "enabled": True, "grants": grants}
        )
        self.assertEqual(response.status_code, 200)
        with patch.object(self, "credentials", credentials):
            profile = await self.login(member)
        self.assertFalse(profile["write"])
        folder = next(
            loc["id"] for loc in profile["locations"] if loc["label"] == "Public"
        )
        for location, suffix in ((folder, b"folder"), ("archive", b"archive")):
            params = {"path": "a.jpg", "location": location}
            result = await member.get(PREVIEW, params=params)
            self.assertEqual(result.content, JPEG + suffix)
            recent = await member.get(
                FILES, params={"location": location, "section": "recent"}
            )
            self.assertEqual(
                [entry["path"] for entry in recent.json()["entries"]], ["a.jpg"]
            )
        for location, path in (
            ("local", "a.jpg"),
            ("team", "a.jpg"),
            (folder, "../a.jpg"),
            (folder, "link.jpg"),
        ):
            result = await member.get(
                PREVIEW, params={"path": path, "location": location}
            )
            self.assertIn(result.status_code, {400, 403, 404})
        await member.post("/api/logout", json={})
        self.assertEqual((await member.get(PREVIEW, params=params)).status_code, 401)

    def media(self):
        path = self.root / "clip.flac"
        path.write_bytes(AUDIO)
        library = Library(self.state / "test.db", Storage(self.root))
        stream = library.storage.open_file(path.name)
        self.addCleanup(stream.close)
        self.enterContext(
            patch.object(library.storage, "open_file", return_value=stream)
        )
        scope: Scope = {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "method": "GET",
            "headers": [],
        }
        request = Request(scope)
        request.state.session = SimpleNamespace(user="user")
        request.state.location = SimpleNamespace(id="local")
        return request, library, stream

    async def test_pinned_descriptor_and_revocation_between_chunks(self):
        request, library, stream = self.media()
        allowed = Mock(return_value=True)
        response = inline.serve(request, "clip.flac", library, allowed)
        name = self.root / "clip.flac"
        name.rename(self.root / "previous")
        name.write_bytes(b"changed")
        chunks = []

        async def send(message: Message) -> None:
            if body := message.get("body"):
                chunks.append(body)
                allowed.return_value = False

        with patch.object(inline, "_CHUNK", 8):
            await response(request.scope, Mock(), send)
        self.assertEqual(chunks, [AUDIO[:8]])
        self.assertTrue(stream.closed)

    async def test_disconnect_before_first_chunk_closes_descriptor(self):
        request, library, stream = self.media()
        response = inline.serve(request, "clip.flac", library, lambda: True)

        async def disconnect(message: Message) -> None:
            raise OSError("disconnected")

        with self.assertRaises(ClientDisconnect):
            await response(request.scope, Mock(), disconnect)
        self.assertTrue(stream.closed)

    def test_revoked_before_response_closes_descriptor(self):
        request, library, stream = self.media()
        with self.assertRaises(HTTPException) as error:
            inline.serve(request, "clip.flac", library, lambda: False)
        self.assertEqual(error.exception.status_code, 401)
        self.assertTrue(stream.closed)
