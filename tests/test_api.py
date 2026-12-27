"""HTTP requests against isolated storage and sessions, with no external services."""

import io
import json
import os
import secrets
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from argon2 import PasswordHasher
from fastapi.responses import RedirectResponse

from app.auth import COOKIE
from app.main import MIB, create_app
from app.scan_client import WorkerError

ORIGIN = "https://files.example:5555"
LOGIN = "/api/login"
SESSION = "/api/session"
FILES = "/api/files"
TEAM = {"id": "team", "label": "Team files", "writable": True}
ARCHIVE = {"id": "archive", "label": "Archive", "writable": False}


class ProviderError(Exception):
    pass


class ApiFixture(unittest.IsolatedAsyncioTestCase):
    password: str
    password_hash: str

    @classmethod
    def setUpClass(cls):
        cls.password = secrets.token_urlsafe(24)
        hasher = PasswordHasher(memory_cost=19456, time_cost=2, parallelism=1)
        cls.password_hash = hasher.hash(cls.password)

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = base / "files"
        self.state = base / "auth"
        self.shares = base / "shares"
        self.root.mkdir()
        self.state.mkdir()
        (self.state / "hash").write_text(self.password_hash)
        self.credentials = {"username": "admin", "password": self.password}
        self.provider = Mock(issuer="https://id.example", client_id="files")
        self.provider.begin.side_effect = lambda: RedirectResponse(
            "https://id.example", 303
        )
        self.provider.clear_flow.side_effect = lambda response: response
        self.helper = SimpleNamespace(
            OIDCError=ProviderError, config_from_env=Mock(return_value=self.provider)
        )
        self.enterContext(patch.dict(sys.modules, {"openid_tool": self.helper}))
        self.enterContext(patch("app.auth.audit"))
        self.enterContext(patch("app.main.audit"))

    def make(self, mode="local", **extra):
        env = {
            "APP_URL": ORIGIN,
            "AUTH_MODE": mode,
            "MAX_UPLOAD_MIB": "1",
            "OIDC_WRITERS": '["writer"]',
            "OIDC_READERS": '["reader"]',
            **extra,
        }
        with patch.dict(os.environ, env, clear=True):
            return create_app(root=self.root, state=self.state, shares=self.shares)

    def make_locations(self, mode="local"):
        for location in ("team", "archive"):
            (self.shares / location).mkdir(parents=True)
        return self.make(mode, FILE_LOCATIONS=json.dumps([TEAM, ARCHIVE]))

    async def client(self, app=None):
        return await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app or self.make()),
                base_url=ORIGIN,
                headers={"origin": ORIGIN, "x-filebrowser": "1"},
            )
        )

    async def login(self, client, sub=None, sid="session"):
        if sub:
            claims = {"sub": sub, "sid": sid, "preferred_username": "admin"}
            self.provider.finish.return_value = claims, None
            response = await client.get("/auth/callback")
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/")
        else:
            response = await client.post(LOGIN, json=self.credentials)
            self.assertEqual(response.status_code, 200)
        cookie = response.headers["set-cookie"].lower()
        for field in ("secure", "httponly", "samesite=lax", "path=/"):
            self.assertIn(field, cookie)
        self.assertNotIn("domain=", cookie)
        profile = (await client.get(SESSION)).json()
        client.headers["x-csrf-token"] = profile["csrf"]
        return profile


class ApiTest(ApiFixture):
    def test_configuration_fails_closed(self):
        for settings in (
            {"mode": "unknown"},
            {"APP_URL": "http://files.example"},
            {"APP_URL": ORIGIN + "/admin"},
            {"MAX_UPLOAD_MIB": "0"},
            {"LAN_LOGIN_IP": "files.example"},
            {"LAN_LOGIN_IP": "192.0.2.5"},
            {"LAN_LOGIN_IP": "192.168.1.10:80"},
            {"mode": "oidc", "OIDC_WRITERS": '["reader"]'},
            {"mode": "oidc", "OIDC_WRITERS": "[]", "OIDC_READERS": "[]"},
            {"mode": "both", "OIDC_AUTO_REGISTER": "yes"},
            {"mode": "oidc", "OIDC_READERS": '"reader"'},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.make(**settings)
        self.helper.config_from_env.return_value = None
        with self.assertRaises(ValueError):
            self.make("oidc")

    async def test_local_does_not_load_oidc_or_expose_private_routes(self):
        client = await self.client()
        self.helper.config_from_env.assert_not_called()
        self.assertEqual((await client.get("/healthz")).json(), {"ok": True})
        self.assertEqual((await client.get(SESSION)).json(), {"mode": "local"})
        self.assertEqual((await client.get("/auth/oidc")).status_code, 404)
        for url in (FILES, "/api/download?path=a"):
            response = await client.get(url)
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertIn(
                "frame-ancestors 'none'", response.headers["content-security-policy"]
            )
        self.assertEqual(
            (await client.post("/api/upload?path=a", content=b"x")).status_code, 401
        )
        for url in ("http://files.example:5555", "https://other.example"):
            self.assertEqual((await client.get(url + SESSION)).status_code, 400)
        wrong = {**self.credentials, "password": "wrong"}
        self.assertEqual((await client.post(LOGIN, json=wrong)).status_code, 401)
        profile = await self.login(client)
        self.assertTrue(profile["local"] and profile["write"])
        self.assertEqual(profile["maxUpload"], MIB)

    async def test_csrf_logout_and_replay(self):
        client = await self.client()
        wrong_origin = {"origin": "https://other.example"}
        for headers in (wrong_origin, {"x-filebrowser": "0"}):
            response = await client.post(LOGIN, headers=headers, json=self.credentials)
            self.assertEqual(response.status_code, 403)
        await self.login(client)
        original = client.cookies[COOKIE]
        for headers in (wrong_origin, {"x-csrf-token": ""}, {"x-filebrowser": "0"}):
            response = await client.post(
                "/api/mkdir", headers=headers, json={"path": "a"}
            )
            self.assertEqual(response.status_code, 403)
        self.assertFalse((self.root / "a").exists())
        self.assertEqual(
            (await client.post("/api/logout", json={})).json(), {"url": "/"}
        )
        self.assertNotIn(COOKIE, client.cookies)
        replay = await client.get(FILES, headers={"cookie": f"{COOKIE}={original}"})
        self.assertEqual(replay.status_code, 401)

    async def test_session_expiration_and_throttling(self):
        client = await self.client()
        for limit in ("IDLE", "LIFETIME"):
            await self.login(client)
            with patch("app.auth." + limit, 0):
                self.assertEqual((await client.get(FILES)).status_code, 401)
            self.assertEqual((await client.get(FILES)).status_code, 401)
        for _ in range(8):
            self.assertEqual((await client.post(LOGIN, json={})).status_code, 400)
        response = await client.post(LOGIN, json=self.credentials)
        self.assertEqual(response.status_code, 429)

    async def test_password_change_revokes_other_local_sessions(self):
        app = self.make()
        first, second = await self.client(app), await self.client(app)
        await self.login(first)
        await self.login(second)
        old = first.cookies[COOKIE]
        body = {"password": self.password, "newPassword": "short"}
        self.assertEqual(
            (await first.post("/api/password", json=body)).status_code, 400
        )
        body["newPassword"] = secrets.token_urlsafe(24)
        self.assertEqual(
            (await first.post("/api/password", json=body)).status_code, 200
        )
        self.assertNotEqual(old, first.cookies[COOKIE])
        self.assertEqual((await second.get(FILES)).status_code, 401)
        self.assertEqual(
            (await second.post(LOGIN, json=self.credentials)).status_code, 401
        )
        self.credentials["password"] = body["newPassword"]
        await self.login(second)

    async def test_disk_reserve_rejects_uploads_and_scans(self):
        client = await self.client()
        await self.login(client)
        options = {
            "pages": [
                {
                    "size": 3,
                    "corners": [[0, 0], [1, 0], [1, 1], [0, 1]],
                    "rotation": 0,
                    "mode": "color",
                }
            ],
            "ocr": False,
        }
        with (
            patch("app.storage.Storage.usage", return_value={"free": 256 * MIB}),
            patch("app.scan_client.process", return_value=b"test"),
        ):
            for url in ("/api/upload?path=a", "/api/scan/jpeg?path=a.jpg"):
                response = await client.post(
                    url, content=b"abc", headers={"x-scan-options": json.dumps(options)}
                )
                self.assertEqual(response.status_code, 507)
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_upload_download_and_actions(self):
        client = await self.client()
        await self.login(client)
        folder = {"path": "Inbox"}
        params = {"path": "Inbox/A B.html"}
        self.assertEqual(
            (await client.post("/api/mkdir", json=folder)).status_code, 200
        )
        for status, content in ((200, b"<b>info</b>"), (409, b"replacement")):
            response = await client.post("/api/upload", params=params, content=content)
            self.assertEqual(response.status_code, status)
        response = await client.get("/api/download", params=params)
        self.assertEqual(response.content, b"<b>info</b>")
        self.assertEqual(response.headers["content-type"], "application/octet-stream")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(
            response.headers["content-disposition"],
            "attachment; filename*=UTF-8''A%20B.html",
        )
        star = await client.post("/api/star", json={**params, "starred": True})
        self.assertEqual(star.status_code, 200)
        move = await client.post("/api/move", json={**folder, "destination": "Done"})
        self.assertEqual(move.status_code, 200)
        for query in ({"q": "html"}, {"section": "starred"}, {"section": "recent"}):
            listing = (await client.get(FILES, params=query)).json()
            self.assertIn("usage", listing)
            (item,) = listing["entries"]
            self.assertTrue(item["starred"])
            self.assertEqual(item["path"], "Done/A B.html")
        for path in ("Done/A B.html", "Done"):
            response = await client.post("/api/delete", json={"path": path})
            self.assertEqual(response.status_code, 200)
        self.assertEqual((await client.get(FILES)).json()["entries"], [])

    async def test_rejects_bad_bodies_paths_and_lengths(self):
        client = await self.client()
        await self.login(client)
        for body in (b"[]", b"{", b'{"path":NaN}', b'{"path":"\\ud800"}'):
            response = await client.post(
                "/api/mkdir", content=body, headers={"content-type": "application/json"}
            )
            self.assertEqual(response.status_code, 400)
        self.assertEqual(
            (await client.post("/api/mkdir", content=b"{}")).status_code, 415
        )
        for path in ("../auth/hash", "/etc", ".hidden"):
            response = await client.get("/api/download", params={"path": path})
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(str(self.root), response.text)
        for value, status in (("x", 411), (str(MIB + 1), 413), ("1", 413), ("9", 400)):
            response = await client.post(
                "/api/upload?path=a", headers={"content-length": value}, content=b"abc"
            )
            self.assertEqual(response.status_code, status)
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_both_without_registration_or_roles_preserves_local_access(self):
        app = self.make("both", OIDC_WRITERS="[]", OIDC_READERS="[]")
        admin, member = await self.client(app), await self.client(app)
        self.assertTrue((await self.login(admin))["admin"])
        self.provider.finish.return_value = ({"sub": "unknown"}, None)
        callback = await member.get("/auth/callback")
        self.assertEqual(callback.headers["location"], "/?signin=failed")
        self.assertEqual((await member.get(FILES)).status_code, 401)
        self.assertEqual((await admin.get("/api/admin/users")).json()["users"], [])

    async def test_auto_registration_requires_a_verified_unlinked_subject(self):
        app = self.make("both", OIDC_AUTO_REGISTER="true")
        admin, member = await self.client(app), await self.client(app)
        await self.login(admin)
        for subject, link in (
            ("a", "link"),
            ("", None),
            (None, None),
            ("x" * 256, None),
        ):
            self.provider.finish.return_value = ({"sub": subject}, link)
            result = await member.get("/auth/callback")
            self.assertEqual(result.headers["location"], "/?signin=failed")
        self.provider.finish.side_effect = ProviderError()
        result = await member.get("/auth/callback")
        self.assertEqual(result.headers["location"], "/?signin=failed")
        self.assertEqual((await member.get(FILES)).status_code, 401)
        self.assertEqual((await admin.get("/api/admin/users")).json()["users"], [])

    async def test_named_openid_roles_remain_separate_from_auto_registration(self):
        app = self.make("both", OIDC_AUTO_REGISTER="true")
        admin = await self.client(app)
        await self.login(admin)
        for subject in ("reader", "writer"):
            member = await self.client(app)
            profile = await self.login(member, subject)
            self.assertEqual(profile["locations"][0]["id"], "local")
            self.assertEqual(profile["write"], subject == "writer")
        self.assertEqual((await admin.get("/api/admin/users")).json()["users"], [])

    async def test_oidc_denies_unlisted_subjects_links_and_local_passwords(self):
        (self.state / "hash").unlink()
        client = await self.client(self.make("oidc"))
        self.assertEqual(
            (await client.post(LOGIN, json=self.credentials)).status_code, 403
        )
        start = await client.get("/auth/oidc")
        self.assertEqual(start.headers["location"], "https://id.example")
        for sub, link in (("unlisted", None), ("writer", "link-session")):
            self.provider.finish.return_value = (
                {"sub": sub, "preferred_username": "admin"},
                link,
            )
            result = await client.get("/auth/callback")
            self.assertEqual(result.headers["location"], "/?signin=failed")
            self.assertEqual((await client.get(FILES)).status_code, 401)
        self.assertEqual(self.provider.clear_flow.call_count, 2)
        profile = await self.login(client, "writer")
        self.assertTrue(profile["write"])
        self.assertFalse(profile["local"])
        self.assertEqual((await client.post("/api/password", json={})).status_code, 403)
        self.provider.logout_url.side_effect = ProviderError()
        self.assertEqual(
            (await client.post("/api/logout", json={})).json(), {"url": "/"}
        )
        self.assertEqual((await client.get(FILES)).status_code, 401)

    async def test_reader_boundaries_and_personal_stars_in_both_mode(self):
        app = self.make("both")
        reader, writer, local = (
            await self.client(app),
            await self.client(app),
            await self.client(app),
        )
        self.assertFalse((await self.login(reader, "reader"))["write"])
        await self.login(writer, "writer")
        await self.login(local)
        self.assertEqual(
            (await writer.post("/api/upload?path=a", content=b"safe")).status_code, 200
        )
        for endpoint in (
            "mkdir",
            "upload?path=a",
            "move",
            "delete",
            "scan/detect",
            "password",
        ):
            result = await reader.post(
                "/api/" + endpoint, json={"path": "a", "destination": "b"}
            )
            self.assertEqual(result.status_code, 403)
        self.assertEqual((await reader.get("/api/download?path=a")).content, b"safe")
        star = await reader.post("/api/star", json={"path": "a", "starred": True})
        self.assertEqual(star.status_code, 200)
        for session in (reader, writer, local):
            items = (await session.get(FILES)).json()["entries"]
            self.assertEqual(items[0]["starred"], session is reader)

    async def test_backchannel_logout_targets_only_matching_session_and_deduplicates(
        self,
    ):
        app = self.make("both")
        first, other, local = (
            await self.client(app),
            await self.client(app),
            await self.client(app),
        )
        await self.login(first, "reader", "one")
        await self.login(other, "reader", "two")
        await self.login(local)
        endpoint = "/auth/logout/backchannel"
        payload = {"logout_token": "fixture"}
        self.provider.validate_logout_token.side_effect = ProviderError()
        self.assertEqual((await first.post(endpoint, data=payload)).status_code, 400)
        self.assertEqual((await first.get(FILES)).status_code, 200)
        self.provider.validate_logout_token.side_effect = None
        self.provider.validate_logout_token.return_value = {
            "sub": "reader",
            "sid": "one",
            "jti": "event",
            "exp": int(time.time()) + 120,
        }
        self.assertEqual((await first.post(endpoint, data=payload)).status_code, 200)
        self.assertEqual((await first.get(FILES)).status_code, 401)
        await self.login(first, "reader", "one")
        self.assertEqual((await first.post(endpoint, data=payload)).status_code, 200)
        for session in (first, other, local):
            self.assertEqual((await session.get(FILES)).status_code, 200)

    def test_invalid_location_settings_fail_at_startup(self):
        for settings in (
            [TEAM, TEAM],
            [{**TEAM, "id": "local"}],
            [{**TEAM, "id": "../auth"}],
            [{**TEAM, "writable": "false"}],
            [{**TEAM, "local_only": 1}],
            [{**TEAM, "require_grant": "false"}],
            [{**TEAM, "source": "//nas.example/team"}],
            [{**TEAM, "filesystem": "unknown"}],
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.make(FILE_LOCATIONS=json.dumps(settings))

    async def test_direct_lan_login_uses_its_own_origin_and_session(self):
        ip = "192.168.1.10"
        host = ip + ":5555"
        lan = "https://" + host
        app = self.make("both", LAN_LOGIN_IP=ip)
        client = await self.client(app)
        self.assertEqual((await client.get(SESSION)).json(), {"mode": "both"})
        await self.login(client, "writer")
        canonical_cookie = client.cookies[COOKIE]
        client.headers["host"] = host
        # Simulate a replay by deliberately retaining the same cookie.
        self.assertEqual((await client.get(SESSION)).json(), {"mode": "local"})
        self.assertEqual((await client.get(FILES)).status_code, 401)
        self.assertEqual((await client.get("/auth/oidc")).status_code, 404)
        self.assertEqual((await client.get("/auth/callback")).status_code, 404)
        self.assertEqual(
            (await client.post(LOGIN, json=self.credentials)).status_code, 403
        )
        client.headers["origin"] = lan
        profile = await self.login(client)
        self.assertTrue(profile["local"])
        self.assertEqual(profile["mode"], "local")
        self.assertNotEqual(client.cookies[COOKIE], canonical_cookie)
        self.assertEqual((await client.get(FILES)).status_code, 200)
        response = await client.post(
            "/api/mkdir", headers={"origin": ORIGIN}, json={"path": "wrong"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse((self.root / "wrong").exists())
        del client.headers["host"]
        self.assertEqual((await client.get(FILES)).status_code, 401)
        for config in (self.make("oidc", LAN_LOGIN_IP=ip), self.make()):
            client = await self.client(config)
            self.assertEqual(
                (await client.get(SESSION, headers={"host": host})).status_code, 400
            )

    async def test_local_only_share_hidden_and_inaccessible_to_oidc_writers(self):
        (self.shares / "team").mkdir(parents=True)
        config = json.dumps([{**TEAM, "local_only": True}])
        app = self.make("both", FILE_LOCATIONS=config)
        local, writer = await self.client(app), await self.client(app)
        self.assertIn(TEAM, (await self.login(local))["locations"])
        profile = await self.login(writer, "writer")
        self.assertTrue(profile["write"])
        self.assertEqual([item["id"] for item in profile["locations"]], ["local"])
        url = "/api/upload?location=team&path=example"
        self.assertEqual((await local.post(url, content=b"private")).status_code, 200)
        response = await writer.get("/api/download?location=team&path=example")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("private", response.text)
        response = await writer.post(
            "/api/delete?location=team", json={"path": "example"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual((self.shares / "team/example").read_bytes(), b"private")

    async def test_location_visibility_and_effective_access(self):
        app = self.make_locations("both")
        writer, reader = await self.client(app), await self.client(app)
        self.assertEqual((await writer.get(SESSION)).json(), {"mode": "both"})
        for location in ("team", "unknown"):
            result = await writer.get(FILES, params={"location": location})
            self.assertEqual(result.status_code, 401)
        locations = [
            {"id": "local", "label": "Local files", "writable": True},
            TEAM,
            ARCHIVE,
        ]
        self.assertCountEqual(
            (await self.login(writer, "writer"))["locations"], locations
        )
        self.assertCountEqual(
            (await self.login(reader, "reader"))["locations"],
            [{**item, "writable": False} for item in locations],
        )
        for client, location in ((writer, "archive"), (reader, "team")):
            source = self.shares / location / "file"
            source.write_bytes(b"unchanged")
            params = {"location": location, "path": "file"}
            response = await client.get("/api/download", params=params)
            self.assertEqual(response.content, b"unchanged")
            response = await client.post(
                "/api/star",
                params={"location": location},
                json={"path": "file", "starred": True},
            )
            self.assertEqual(response.status_code, 200)
            for action in ("mkdir", "move", "delete", "upload", "scan/pdf"):
                with self.subTest(location=location, action=action):
                    denied = await client.post(
                        "/api/" + action,
                        params=params,
                        json={"path": "file", "destination": "other"},
                    )
                    self.assertEqual(denied.status_code, 403)
            self.assertEqual(source.read_bytes(), b"unchanged")
        query = {"location": "archive", "section": "starred"}
        self.assertEqual((await reader.get(FILES, params=query)).json()["entries"], [])
        self.assertEqual(
            len((await writer.get(FILES, params=query)).json()["entries"]), 1
        )

    async def test_location_routing_and_independent_libraries(self):
        client = await self.client(self.make_locations())
        await self.login(client)
        team = {"location": "team"}
        path = "Inbox/report.pdf"
        local = self.root / path
        local.parent.mkdir()
        local.write_bytes(b"local")
        result = await client.post("/api/mkdir", params=team, json={"path": "Inbox"})
        self.assertEqual(result.status_code, 200)
        remote = self.shares / "team" / path
        result = await client.post(
            "/api/upload", params={**team, "path": path}, content=b"remote"
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual(remote.read_bytes(), b"remote")
        self.assertEqual(
            (await client.get(FILES + "?section=recent")).json()["entries"], []
        )
        for params, expected in (
            ({}, b"local"),
            ({"location": "local"}, b"local"),
            (team, b"remote"),
        ):
            response = await client.get(
                "/api/download", params={**params, "path": path}
            )
            self.assertEqual(response.content, expected)

        async def paths(location, section):
            response = await client.get(
                FILES, params={"location": location, "section": section}
            )
            self.assertEqual(response.status_code, 200)
            return [item["path"] for item in response.json()["entries"]]

        for params in ({}, team):
            response = await client.post(
                "/api/star", params=params, json={"path": path, "starred": True}
            )
            self.assertEqual(response.status_code, 200)
        moved = await client.post(
            "/api/move", params=team, json={"path": "Inbox", "destination": "Sent"}
        )
        self.assertEqual(moved.status_code, 200)
        for section in ("starred", "recent"):
            self.assertEqual(await paths("team", section), ["Sent/report.pdf"])
            self.assertEqual(await paths("local", section), [path])
        moved_back = await client.post(
            "/api/move", params=team, json={"path": "Sent", "destination": "Inbox"}
        )
        self.assertEqual(moved_back.status_code, 200)
        deleted = await client.post("/api/delete", params=team, json={"path": path})
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(remote.exists())
        self.assertEqual(local.read_bytes(), b"local")
        remote.write_bytes(b"replacement")
        for section in ("starred", "recent"):
            self.assertEqual(await paths("team", section), [])
            self.assertEqual(await paths("local", section), [path])

    async def test_scan_saves_and_indexes_in_selected_location_only(self):
        client = await self.client(self.make_locations())
        await self.login(client)
        page = {
            "size": 3,
            "corners": [[0, 0], [1, 0], [1, 1], [0, 1]],
            "mode": "color",
            "rotation": 0,
        }
        headers = {"x-scan-options": json.dumps({"pages": [page], "ocr": False})}
        path = "receipt.pdf"
        (self.root / path).write_bytes(b"local")
        with patch("app.scan_client.process", return_value=b"%PDF-example"):
            result = await client.post(
                "/api/scan/pdf",
                params={"location": "team", "path": path},
                content=b"abc",
                headers=headers,
            )
        self.assertEqual(result.status_code, 200)
        self.assertEqual((self.shares / "team" / path).read_bytes(), b"%PDF-example")
        self.assertEqual((self.root / path).read_bytes(), b"local")
        for location, expected in (("local", []), ("team", [path])):
            result = await client.get(
                FILES, params={"location": location, "section": "scans"}
            )
            self.assertEqual([e["path"] for e in result.json()["entries"]], expected)

    async def test_invalid_location_never_defaults_to_local(self):
        client = await self.client(self.make_locations())
        await self.login(client)
        worker = self.enterContext(patch("app.scan_client.process", return_value=b"[]"))
        for query in (
            "location=",
            "location=missing",
            "location=../auth",
            "location=team&location=local",
            "location=team&location=team",
        ):
            with self.subTest(query=query):
                self.assertEqual(
                    (await client.get(FILES + "?" + query)).status_code, 400
                )
                result = await client.post(
                    "/api/mkdir?" + query, json={"path": "wrong"}
                )
                self.assertEqual(result.status_code, 400)
                result = await client.post("/api/scan/detect?" + query, content=b"abc")
                self.assertEqual(result.status_code, 400)
        worker.assert_not_called()
        result = await client.get("/api/download?location=team&path=../archive/file")
        self.assertEqual(result.status_code, 400)
        self.assertFalse((self.root / "wrong").exists())
        self.assertFalse((self.shares / "team/wrong").exists())

    async def test_automount_matches_open_descriptor_and_rechecks_cached_location(self):
        config = [{**TEAM, "filesystem": "cifs", "source": "//nas.example/Team files"}]
        root = self.shares / "team"
        root.mkdir(parents=True)
        client = await self.client(self.make(FILE_LOCATIONS=json.dumps(config)))
        await self.login(client)
        original = Path.open
        mount_id = 45

        def proc_files(path, *args, **kwargs):
            if path.parent == Path("/proc/self/fdinfo"):
                self.assertTrue(os.path.samestat(os.fstat(int(path.name)), root.stat()))
                return io.StringIO(f"mnt_id:\t{mount_id}\n")
            if path == Path("/proc/self/mountinfo"):
                return io.StringIO(
                    f"42 1 0:53 / {root} rw - autofs systemd-1 rw\n"
                    f"45 42 0:54 / {root} rw - cifs //nas.example/Team\\040files rw\n"
                    f"46 42 0:55 / {root} rw - cifs //nas.example/Wrong rw\n"
                )
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", proc_files):
            for mount_id, expected in ((42, 503), (45, 200), (46, 503), (45, 200)):
                result = await client.get(FILES + "?location=team")
                self.assertEqual(result.status_code, expected)
                if expected == 503:
                    denied = await client.post(
                        "/api/mkdir?location=team", json={"path": "wrong"}
                    )
                    self.assertEqual(denied.status_code, 503)
        self.assertFalse((root / "wrong").exists())

    async def test_upload_rechecks_session_after_slow_storage_sync(self):
        client = await self.client(self.make_locations())
        await self.login(client)
        expire = patch("app.auth.IDLE", 0)
        with patch(
            "app.storage.os.fsync", side_effect=lambda fd: self.enterContext(expire)
        ):
            result = await client.post(
                "/api/upload?location=team&path=test", content=b"data"
            )
        self.assertEqual(result.status_code, 401)
        self.assertEqual(list((self.shares / "team").iterdir()), [])

    async def test_offline_locations_never_write_to_mount_placeholders(self):
        locations = [{**TEAM, "filesystem": "cifs"}, {**ARCHIVE, "writable": True}]
        placeholder = self.shares / "team"
        placeholder.mkdir(parents=True)
        client = await self.client(self.make(FILE_LOCATIONS=json.dumps(locations)))
        await self.login(client)
        for name in ("team", "archive"):
            with self.subTest(location=name):
                query = {"location": name}
                response = await client.get(FILES, params=query)
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(str(self.shares), response.text)
                response = await client.post(
                    "/api/mkdir", params=query, json={"path": "wrong"}
                )
                self.assertEqual(response.status_code, 503)
        self.assertEqual(list(placeholder.iterdir()), [])
        self.assertFalse((self.shares / "archive").exists())
        self.assertEqual((await client.get(FILES)).json()["entries"], [])

    async def test_scan_uses_selected_folder_and_fails_without_partial_files(self):
        client = await self.client()
        await self.login(client)
        (self.root / "Inbox").mkdir()
        page = {
            "size": 3,
            "corners": [[0, 0], [1, 0], [1, 1], [0, 1]],
            "rotation": 0,
            "mode": "mono",
        }
        opts = {"pages": [page], "ocr": True}
        headers = {"x-scan-options": json.dumps(opts)}
        path = "Inbox/Receipt.pdf"
        target = self.root / path
        with patch("app.scan_client.process") as worker:
            worker.side_effect = WorkerError(503, "Unavailable.")
            response = await client.post(
                "/api/scan/pdf", params={"path": path}, content=b"abc", headers=headers
            )
            self.assertEqual(response.status_code, 503)
            self.assertFalse(target.exists())
            worker.side_effect = None
            worker.return_value = b"%PDF-example"
            response = await client.post(
                "/api/scan/pdf", params={"path": path}, content=b"abc", headers=headers
            )
            self.assertEqual(response.status_code, 200)
            worker.assert_called_with("pdf", b"abc", opts)
        self.assertEqual(target.read_bytes(), b"%PDF-example")
        listing = (await client.get(FILES, params={"section": "scans"})).json()
        self.assertEqual([item["path"] for item in listing["entries"]], [path])
