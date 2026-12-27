"""Managed local and OpenID accounts, permissions and revocation through the HTTP API."""

import json
import secrets
import sqlite3
from contextlib import closing
from unittest.mock import patch

from tests.test_api import ARCHIVE, FILES, LOGIN, SESSION, TEAM, ApiFixture

USERS = "/api/admin/users"
DELETE = USERS + "/delete"
FOLDER = {"location": "local", "path": "Documents/Example", "writable": True}
SHARE = {"location": "team", "path": "", "writable": False}


class AdministratorTest(ApiFixture):
    async def test_upgrade_preserves_existing_accounts_without_elevating_them(self):
        db = self.state / "accounts.db"
        db.touch(mode=0o600)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE accounts (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL, enabled INTEGER NOT NULL,
                    revision INTEGER NOT NULL, grants TEXT NOT NULL
                );
                CREATE TABLE oidc_accounts (
                    id TEXT PRIMARY KEY, issuer TEXT NOT NULL, client_id TEXT NOT NULL,
                    subject TEXT NOT NULL, username TEXT NOT NULL, enabled INTEGER NOT NULL,
                    revision INTEGER NOT NULL, grants TEXT NOT NULL,
                    UNIQUE (issuer, client_id, subject)
                );
            """)
            conn.execute(
                "INSERT INTO accounts VALUES ('member', 'Sam', ?, 1, 3, '[]')",
                (self.password_hash,),
            )
            conn.execute(
                "INSERT INTO oidc_accounts VALUES ('oidc-one', ?, ?, 'one', 'Sam', 0, 4, '[]')",
                (self.provider.issuer, self.provider.client_id),
            )
        for _ in range(2):
            owner = await self.client(self.make("both"))
            await self.login(owner)
            users = (await owner.get(USERS)).json()["users"]
            self.assertEqual(
                {u["id"]: (u["enabled"], u["revision"], u["admin"]) for u in users},
                {"member": (True, 3, False), "oidc-one": (False, 4, False)},
            )

    async def test_admins_manage_each_other_and_cannot_modify_original_admin(self):
        app = self.make("both", OIDC_AUTO_REGISTER="true")
        owner, local, oidc = [await self.client(app) for _ in range(3)]
        await self.login(owner)
        await self.login(oidc, "person")
        (registered,) = (await owner.get(USERS)).json()["users"]
        # A matching provider display name never identifies the original account.
        self.assertEqual(registered.pop("oidc")["subject"], "person")
        result = await owner.post(USERS, json={**registered, "admin": True})
        self.assertEqual(result.status_code, 200)
        self.assertTrue((await self.login(oidc, "person"))["admin"])
        fields = {
            "username": "Sam",
            "password": secrets.token_urlsafe(24),
            "enabled": True,
            "grants": [],
            "admin": True,
        }
        self.assertEqual((await oidc.post(USERS, json=fields)).status_code, 200)
        with patch.object(self, "credentials", fields):
            self.assertTrue((await self.login(local))["admin"])
        users = (await local.get(USERS)).json()["users"]
        self.assertEqual(len(users), 2)
        (peer,) = [u for u in users if "oidc" in u]
        peer.pop("oidc")
        demote = await local.post(USERS, json={**peer, "admin": False})
        self.assertEqual(demote.status_code, 200)
        self.assertEqual((await oidc.get(USERS)).status_code, 401)
        self.assertFalse((await self.login(oidc, "person"))["admin"])
        (peer,) = [u for u in (await local.get(USERS)).json()["users"] if "oidc" in u]
        peer.pop("oidc")
        promote = await local.post(USERS, json={**peer, "admin": True})
        self.assertEqual(promote.status_code, 200)
        self.assertTrue((await self.login(oidc, "person"))["admin"])
        (sam,) = [u for u in users if u["username"] == "Sam"]
        disabled = await oidc.post(USERS, json={**sam, "enabled": False})
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual((await local.get(USERS)).status_code, 401)
        reserved = await oidc.post(USERS, json={**fields, "username": "ADMIN"})
        self.assertEqual(reserved.status_code, 409)
        fake = {"id": "", "revision": 1}
        result = await oidc.post(USERS, json={**fields, **fake, "username": "admin"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual((await oidc.post(DELETE, json=fake)).status_code, 409)
        self.assertEqual((await owner.get(USERS)).status_code, 200)
        self.assertEqual((self.state / "hash").read_text(), self.password_hash)


class UserApiTest(ApiFixture):
    async def asyncSetUp(self):
        self.folder = self.root / "Documents/Example"
        self.folder.mkdir(parents=True)
        (self.folder / "note.txt").write_bytes(b"approved")
        (self.folder.parent / "private.txt").write_bytes(b"sibling")
        self.team = self.shares / "team"
        self.team.mkdir(parents=True)
        (self.team / "note.txt").write_bytes(b"team")
        (self.shares / "archive").mkdir()
        self.config = json.dumps([{**TEAM, "local_only": True}, ARCHIVE])
        self.app = self.make("both", FILE_LOCATIONS=self.config)
        self.admin = await self.client(self.app)
        self.assertTrue((await self.login(self.admin))["admin"])
        self.account = {"username": "Casey.1", "password": secrets.token_urlsafe(24)}

    async def users(self):
        response = await self.admin.get(USERS)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.account["password"], response.text)
        self.assertNotIn("$argon2", response.text)
        return response.json()["users"]

    async def create(self, *grants):
        body = {**self.account, "enabled": True, "grants": list(grants)}
        response = await self.admin.post(USERS, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"ok": True})
        (user,) = await self.users()
        self.assertNotIn("password", user)
        self.assertIs(user["admin"], False)
        self.assertEqual(user["username"], self.account["username"])
        self.assertCountEqual(user["grants"], list(grants))
        return user

    async def sign_in(self, *, admin=False):
        client = await self.client(self.app)
        with patch.object(self, "credentials", self.account):
            profile = await self.login(client)
        self.assertTrue(profile["local"])
        self.assertIs(profile["admin"], admin)
        return client, profile

    async def test_ordinary_users_cannot_manage_users_or_promote_themselves(self):
        anonymous = await self.client(self.app)
        self.assertEqual((await anonymous.get(USERS)).status_code, 401)
        response = await self.admin.get(USERS)
        self.assertIs(response.json()["canManageLocalAdmins"], True)
        locations = {
            item["id"]: item["writable"] for item in response.json()["locations"]
        }
        self.assertEqual(locations, {"local": True, "team": True, "archive": False})
        body = {**self.account, "enabled": True, "grants": []}
        denied = await self.admin.post(USERS, json=body, headers={"x-csrf-token": ""})
        self.assertEqual(denied.status_code, 403)

        user = await self.create(FOLDER)
        local, _ = await self.sign_in()
        oidc = await self.client(self.app)
        # The mock provider deliberately returns "admin" as its display name.
        provider_profile = await self.login(oidc, "writer")
        self.assertFalse(provider_profile["admin"])
        self.assertNotIn("team", [item["id"] for item in provider_profile["locations"]])
        for client in (local, oidc):
            self.assertEqual((await client.get(USERS)).status_code, 403)
            promote = await client.post(USERS, json={**user, "admin": True})
            self.assertEqual(promote.status_code, 403)
            edit = await client.post(USERS, json={**user, "enabled": False})
            self.assertEqual(edit.status_code, 403)
            remove = await client.post(
                DELETE, json={"id": user["id"], "revision": user["revision"]}
            )
            self.assertEqual(remove.status_code, 403)
        self.assertEqual(await self.users(), [user])

    async def test_local_admin_promotion_and_demotion_restore_saved_grants(self):
        user = await self.create(SHARE)
        initial, before = await self.sign_in()
        for value in ("true", 1, None):
            invalid = await self.admin.post(USERS, json={**user, "admin": value})
            self.assertEqual(invalid.status_code, 400)
        promote = await self.admin.post(USERS, json={**user, "admin": True})
        self.assertEqual(promote.status_code, 200)
        self.assertEqual((await initial.get(FILES)).status_code, 401)
        (promoted,) = await self.users()
        self.assertIs(promoted["admin"], True)
        self.assertEqual(promoted["grants"], [SHARE])

        # An older client saving the other fields must preserve the role.
        edit = {key: value for key, value in promoted.items() if key != "admin"}
        self.assertEqual((await self.admin.post(USERS, json=edit)).status_code, 200)
        manager, profile = await self.sign_in(admin=True)
        self.assertTrue(profile["write"])
        self.assertEqual((await manager.get(FILES)).status_code, 200)
        listing = await manager.get(USERS)
        self.assertEqual(listing.status_code, 200)
        self.assertTrue(listing.json()["canManageLocalAdmins"])

        (current,) = await self.users()
        demote = await self.admin.post(USERS, json={**current, "admin": False})
        self.assertEqual(demote.status_code, 200)
        self.assertEqual((await manager.get(USERS)).status_code, 401)
        ordinary, after = await self.sign_in()
        self.assertEqual(after["locations"], before["locations"])
        self.assertFalse(after["write"])
        self.assertEqual((await ordinary.get(USERS)).status_code, 403)

    async def test_managed_admin_changes_only_own_password_and_keeps_role(self):
        body = {**self.account, "admin": True, "enabled": True, "grants": []}
        self.assertEqual((await self.admin.post(USERS, json=body)).status_code, 200)
        manager, _ = await self.sign_in(admin=True)
        other_session, _ = await self.sign_in(admin=True)
        replacement = secrets.token_urlsafe(24)
        changed = await manager.post(
            "/api/password",
            json={"password": self.account["password"], "newPassword": replacement},
        )
        self.assertEqual(changed.status_code, 200)
        self.assertIs((await manager.get(SESSION)).json()["admin"], True)
        self.assertEqual((await other_session.get(USERS)).status_code, 401)
        self.assertEqual(
            (await other_session.post(LOGIN, json=self.account)).status_code, 401
        )
        self.account["password"] = replacement
        await self.sign_in(admin=True)
        self.assertEqual((self.state / "hash").read_text(), self.password_hash)
        self.assertEqual((await self.admin.get(USERS)).status_code, 200)

    async def test_ungranted_user_has_no_default_location(self):
        await self.create()
        member, profile = await self.sign_in()
        self.assertEqual(profile["locations"], [])
        for url in (
            FILES,
            FILES + "?location=local",
            FILES + "?location=team",
            "/api/download?path=Documents/private.txt",
        ):
            with self.subTest(url=url):
                result = await member.get(url)
                self.assertEqual(result.status_code, 400)
                self.assertNotIn(b"sibling", result.content)

    async def test_managed_folder_is_rooted_and_share_access_is_read_only(self):
        await self.create(FOLDER, SHARE)
        member, profile = await self.sign_in()
        self.assertEqual(len(profile["locations"]), 2)
        folder = next(
            item for item in profile["locations"] if item["id"].startswith("folder-")
        )
        self.assertEqual(folder["kind"], "folder")
        self.assertTrue(folder["writable"])
        scoped = {"location": folder["id"]}
        for location in ("local", "archive", "missing"):
            result = await member.get(FILES, params={"location": location})
            self.assertEqual(result.status_code, 400)
        self.assertEqual((await member.get(FILES)).status_code, 400)
        listing = (await member.get(FILES, params=scoped)).json()
        self.assertEqual([entry["path"] for entry in listing["entries"]], ["note.txt"])
        result = await member.get(
            "/api/download", params={**scoped, "path": "../private.txt"}
        )
        self.assertEqual(result.status_code, 400)
        self.assertNotIn(b"sibling", result.content)
        result = await member.post(
            "/api/upload", params={**scoped, "path": "new"}, content=b"ok"
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual((self.folder / "new").read_bytes(), b"ok")
        self.assertFalse((self.root / "new").exists())
        result = await member.get("/api/download?location=team&path=note.txt")
        self.assertEqual(result.content, b"team")
        denied_write = await member.post(
            "/api/delete?location=team", json={"path": "note.txt"}
        )
        self.assertEqual(denied_write.status_code, 403)
        star = await member.post(
            "/api/star?location=team", json={"path": "note.txt", "starred": True}
        )
        self.assertEqual(star.status_code, 200)
        favorites = await member.get(FILES, params={**scoped, "section": "starred"})
        self.assertEqual(favorites.json()["entries"], [])

    async def test_scan_publishes_only_inside_a_writable_grant(self):
        await self.create(FOLDER, SHARE)
        member, profile = await self.sign_in()
        folder = next(
            item["id"]
            for item in profile["locations"]
            if item["id"].startswith("folder-")
        )
        page = {
            "size": 3,
            "corners": [[0, 0], [1, 0], [1, 1], [0, 1]],
            "mode": "mono",
            "rotation": 0,
        }
        headers = {"x-scan-options": json.dumps({"pages": [page], "ocr": True})}
        with patch("app.scan_client.process", return_value=b"%PDF-fixture") as worker:
            for location, expected in (("local", 400), ("team", 403), (folder, 200)):
                response = await member.post(
                    "/api/scan/pdf",
                    params={"location": location, "path": "scan.pdf"},
                    headers=headers,
                    content=b"abc",
                )
                self.assertEqual(response.status_code, expected)
            worker.assert_called_once()
        self.assertEqual((self.folder / "scan.pdf").read_bytes(), b"%PDF-fixture")
        self.assertFalse((self.team / "scan.pdf").exists())
        self.assertFalse((self.root / "scan.pdf").exists())

    async def test_sibling_grants_keep_personal_paths_relative_and_separate(self):
        second = "Documents/Example-2"
        (self.root / second).mkdir()
        (self.root / second / "note.txt").write_bytes(b"other")
        await self.create(FOLDER, {**FOLDER, "path": second, "writable": False})
        member, profile = await self.sign_in()
        ids = {item["writable"]: item["id"] for item in profile["locations"]}
        params = {"location": ids[True]}
        opened = await member.get(
            "/api/download", params={**params, "path": "note.txt"}
        )
        self.assertEqual(opened.content, b"approved")
        star = await member.post(
            "/api/star", params=params, json={"path": "note.txt", "starred": True}
        )
        self.assertEqual(star.status_code, 200)
        for section in ("starred", "recent"):
            for writable, expected in ((True, ["note.txt"]), (False, [])):
                result = await member.get(
                    FILES, params={"location": ids[writable], "section": section}
                )
                self.assertEqual(
                    [e["path"] for e in result.json()["entries"]], expected
                )
        listing = await member.get(FILES, params={"location": ids[False]})
        self.assertFalse(listing.json()["entries"][0]["starred"])

        # Reusing a folder name must not give access to the replacement.
        self.folder.rename(self.folder.with_name("Moved"))
        self.folder.mkdir()
        (self.folder / "note.txt").write_bytes(b"replacement")
        denied = await member.get(
            "/api/download", params={**params, "path": "note.txt"}
        )
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(b"replacement", denied.content)

    async def test_recreated_username_does_not_inherit_favorites(self):
        original = await self.create(SHARE)
        member, _ = await self.sign_in()
        starred = await member.post(
            "/api/star?location=team", json={"path": "note.txt", "starred": True}
        )
        self.assertEqual(starred.status_code, 200)
        favorites = FILES + "?location=team&section=starred"
        self.assertEqual(len((await member.get(favorites)).json()["entries"]), 1)
        key = {"id": original["id"], "revision": original["revision"]}
        self.assertEqual((await self.admin.post(DELETE, json=key)).status_code, 200)
        replacement = await self.create(SHARE)
        self.assertNotEqual(original["id"], replacement["id"])
        self.assertEqual((await member.get(favorites)).status_code, 401)
        fresh, _ = await self.sign_in()
        self.assertEqual((await fresh.get(favorites)).json()["entries"], [])

    async def test_rejects_invalid_accounts_and_overlapping_grants(self):
        create = {**self.account, "enabled": True, "grants": []}
        invalid_cases: list[dict] = [
            {"admin": "false"},
            {"admin": 0},
            {"username": "name with spaces"},
            {"username": "a" * 65},
            {"username": "_leading"},
            {"password": "a" * 14},
            {"password": "a" * 513},
            {"grants": [{**FOLDER, "path": ""}]},
            {"grants": [{**FOLDER, "path": "../auth"}]},
            {"grants": [FOLDER, FOLDER]},
            {"grants": [FOLDER, {**FOLDER, "path": "Documents"}]},
            {"grants": [{**FOLDER, "path": "Documents"}, FOLDER]},
            {"grants": [{**SHARE, "path": "some/subfolder"}]},
            {"grants": [{**SHARE, "location": "unknown"}]},
            {"grants": [{**SHARE, "location": "archive", "writable": True}]},
            {"grants": [{**SHARE, "writable": "false"}]},
        ]
        for index, invalid in enumerate(invalid_cases):
            with self.subTest(index=index, fields=list(invalid)):
                result = await self.admin.post(USERS, json={**create, **invalid})
                self.assertEqual(result.status_code, 400)
        self.assertEqual(await self.users(), [])

    async def test_admin_and_existing_names_are_reserved_across_restarts(self):
        user = await self.create(SHARE)
        self.app = self.make("both", FILE_LOCATIONS=self.config)
        self.admin = await self.client(self.app)
        await self.login(self.admin)
        for name in ("Admin", self.account["username"].upper()):
            result = await self.admin.post(
                USERS,
                json={**self.account, "username": name, "enabled": True, "grants": []},
            )
            self.assertEqual(result.status_code, 409)
        self.assertEqual(await self.users(), [user])
        _, profile = await self.sign_in()
        self.assertEqual([item["id"] for item in profile["locations"]], ["team"])

    async def test_edits_disable_and_delete_revoke_sessions_and_check_revision(self):
        original = await self.create(FOLDER)
        member, _ = await self.sign_in()
        renamed = await self.admin.post(
            USERS, json={**original, "username": "SomeoneElse"}
        )
        self.assertEqual(renamed.status_code, 400)
        update = await self.admin.post(USERS, json={**original, "grants": [SHARE]})
        self.assertEqual(update.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        stale = {"id": original["id"], "revision": original["revision"]}
        self.assertEqual((await self.admin.post(USERS, json=original)).status_code, 409)
        self.assertEqual((await self.admin.post(DELETE, json=stale)).status_code, 409)
        member, profile = await self.sign_in()
        self.assertEqual([item["id"] for item in profile["locations"]], ["team"])
        (updated,) = await self.users()
        disabled = await self.admin.post(USERS, json={**updated, "enabled": False})
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        self.assertEqual((await member.post(LOGIN, json=self.account)).status_code, 401)
        (disabled_user,) = await self.users()
        enabled = await self.admin.post(USERS, json={**disabled_user, "enabled": True})
        self.assertEqual(enabled.status_code, 200)
        member, _ = await self.sign_in()
        (latest,) = await self.users()
        removed = await self.admin.post(
            DELETE, json={"id": latest["id"], "revision": latest["revision"]}
        )
        self.assertEqual(removed.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        self.assertEqual((await member.post(LOGIN, json=self.account)).status_code, 401)
        self.assertEqual(await self.users(), [])
        self.assertTrue((self.folder / "note.txt").exists())

    async def test_self_service_password_change_and_admin_reset(self):
        await self.create(SHARE)
        first, _ = await self.sign_in()
        second, _ = await self.sign_in()
        new = secrets.token_urlsafe(24)
        result = await first.post(
            "/api/password",
            json={"password": self.account["password"], "newPassword": new},
        )
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await second.get(FILES)).status_code, 401)
        self.assertEqual((await second.post(LOGIN, json=self.account)).status_code, 401)
        self.assertFalse((await first.get(SESSION)).json()["admin"])
        self.account["password"] = new
        member, _ = await self.sign_in()
        (user,) = await self.users()
        reset = secrets.token_urlsafe(24)
        response = await self.admin.post(USERS, json={**user, "password": reset})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        self.assertEqual((await first.post(LOGIN, json=self.account)).status_code, 401)
        self.account["password"] = reset
        await self.sign_in()
        self.assertEqual((self.state / "hash").read_text(), self.password_hash)

    async def test_revocation_even_when_a_share_disappears(self):
        account = await self.create({**SHARE, "writable": True}, FOLDER)
        self.app = self.make("both")
        self.admin = await self.client(self.app)
        await self.login(self.admin)
        member, profile = await self.sign_in()
        self.assertEqual([i.get("kind") for i in profile["locations"]], ["folder"])
        result = await self.admin.post(USERS, json={**account, "enabled": False})
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        self.assertEqual((await member.post(LOGIN, json=self.account)).status_code, 401)


class OidcRegistrationTest(ApiFixture):
    async def asyncSetUp(self):
        self.folder = self.root / "Documents/Example"
        self.folder.mkdir(parents=True)
        (self.shares / "team").mkdir(parents=True)
        (self.shares / "archive").mkdir()
        (self.shares / "archive/note.txt").write_bytes(b"archive")
        await self.restart()

    async def restart(self):
        self.app = self.make(
            "both",
            OIDC_AUTO_REGISTER="true",
            OIDC_WRITERS="[]",
            OIDC_READERS="[]",
            FILE_LOCATIONS=json.dumps([{**TEAM, "local_only": True}, ARCHIVE]),
        )
        self.admin = await self.client(self.app)
        self.assertTrue((await self.login(self.admin))["admin"])

    async def member(self, subject="first", *, admin=False):
        client = await self.client(self.app)
        profile = await self.login(client, subject)
        self.assertFalse(profile["local"])
        self.assertIs(profile["admin"], admin)
        return client, profile

    async def account(self, subject="first"):
        users = (await self.admin.get(USERS)).json()["users"]
        identity = {"issuer": self.provider.issuer, "subject": subject}
        (user,) = [row for row in users if row.get("oidc") == identity]
        return user

    async def edit(self, user, **changes):
        fields = ("id", "revision", "username", "enabled", "grants")
        body = {key: user[key] for key in fields}
        return await self.admin.post(USERS, json={**body, **changes})

    async def test_registration_grants_no_files_admin_or_password_access(self):
        member, profile = await self.member()
        self.assertEqual(profile["locations"], [])
        self.assertFalse(profile["write"])
        user = await self.account()
        # The provider display name deliberately matches the bootstrap admin.
        self.assertEqual(user["username"], "admin")
        self.assertIs(user["admin"], False)
        self.assertTrue(user["enabled"])
        self.assertEqual(user["grants"], [])
        for query in ("", "?location=local", "?location=archive", "?location=team"):
            self.assertEqual((await member.get(FILES + query)).status_code, 400)
        self.assertEqual((await member.get(USERS)).status_code, 403)
        self.assertEqual((await member.post(USERS, json={})).status_code, 403)
        password = secrets.token_urlsafe(24)
        change = await member.post(
            "/api/password", json={"password": self.password, "newPassword": password}
        )
        self.assertEqual(change.status_code, 403)
        self.assertEqual((await self.edit(user, password=password)).status_code, 400)
        self.assertEqual((await self.edit(user, grants=[SHARE])).status_code, 400)
        self.assertEqual(await self.account(), user)

    async def test_oidc_admin_manages_regular_users_but_keeps_provider_boundaries(self):
        first, _ = await self.member()
        user = await self.account()
        forged = await first.post(
            USERS, json={"id": user["id"], "revision": user["revision"], "admin": True}
        )
        self.assertEqual(forged.status_code, 403)
        archive = {**SHARE, "location": "archive"}
        promote = await self.edit(user, admin=True, grants=[archive])
        self.assertEqual(promote.status_code, 200)
        self.assertEqual((await first.get(FILES)).status_code, 401)
        self.assertIs((await self.account())["admin"], True)
        manager, profile = await self.member(admin=True)
        self.assertNotIn("team", [loc["id"] for loc in profile["locations"]])
        self.assertEqual((await manager.get(FILES + "?location=team")).status_code, 400)
        change = await manager.post(
            "/api/password",
            json={"password": self.password, "newPassword": secrets.token_urlsafe(24)},
        )
        self.assertEqual(change.status_code, 403)
        self.assertEqual((self.state / "hash").read_text(), self.password_hash)

        regular = {
            "username": "regular",
            "password": secrets.token_urlsafe(24),
            "enabled": True,
            "grants": [archive],
        }
        self.assertEqual((await manager.post(USERS, json=regular)).status_code, 200)
        listing = (await manager.get(USERS)).json()
        self.assertFalse(listing["canManageLocalAdmins"])
        blocked = await manager.post(
            USERS, json={**regular, "username": "new", "admin": True}
        )
        self.assertEqual(blocked.status_code, 403)
        (created,) = [row for row in listing["users"] if row["username"] == "regular"]
        self.assertIs(created["admin"], False)
        private = await manager.post(USERS, json={**created, "grants": [SHARE]})
        self.assertEqual(private.status_code, 400)
        update = await manager.post(USERS, json={**created, "enabled": False})
        self.assertEqual(update.status_code, 200)

        demote = await self.edit(await self.account(), admin=False)
        self.assertEqual(demote.status_code, 200)
        self.assertEqual((await manager.get(USERS)).status_code, 401)
        ordinary, profile = await self.member()
        self.assertEqual(profile["locations"], [ARCHIVE])
        self.assertEqual((await ordinary.get(USERS)).status_code, 403)

    async def test_oidc_admin_cannot_delegate_or_take_over_local_only_grants(self):
        await self.member()
        promote = await self.edit(await self.account(), admin=True)
        self.assertEqual(promote.status_code, 200)
        manager, _ = await self.member(admin=True)
        body = {
            "username": "restricted",
            "password": secrets.token_urlsafe(24),
            "enabled": True,
            "grants": [SHARE],
        }
        self.assertEqual((await manager.post(USERS, json=body)).status_code, 400)
        self.assertEqual((await self.admin.post(USERS, json=body)).status_code, 200)
        users = (await self.admin.get(USERS)).json()["users"]
        (protected,) = [row for row in users if row["username"] == "restricted"]
        visible = (await manager.get(USERS)).json()["users"]
        self.assertNotIn(protected["id"], [row["id"] for row in visible])

        # Even knowing the current ID and revision must not authorize a change.
        attempts: list[dict] = [{"grants": []}, {"password": secrets.token_urlsafe(24)}]
        for changes in attempts:
            result = await manager.post(USERS, json={**protected, **changes})
            self.assertEqual(result.status_code, 403)
        key = {"id": protected["id"], "revision": protected["revision"]}
        self.assertEqual((await manager.post(DELETE, json=key)).status_code, 403)
        self.assertEqual((await self.admin.get(USERS)).json()["users"], users)

    async def test_explicit_grants_persist_for_subject_only_across_restart(self):
        first, _ = await self.member()
        original = await self.account()
        archive = {**SHARE, "location": "archive"}
        result = await self.edit(original, grants=[FOLDER, archive])
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await first.get(FILES)).status_code, 401)
        await self.restart()
        returning, profile = await self.member()
        self.assertEqual((await self.account())["id"], original["id"])
        self.assertEqual(len(profile["locations"]), 2)
        folder = next(
            item["id"]
            for item in profile["locations"]
            if item["id"].startswith("folder-")
        )
        upload = await returning.post(
            "/api/upload",
            params={"location": folder, "path": "report"},
            content=b"approved",
        )
        self.assertEqual(upload.status_code, 200)
        self.assertEqual((self.folder / "report").read_bytes(), b"approved")
        download = await returning.get("/api/download?location=archive&path=note.txt")
        self.assertEqual(download.content, b"archive")
        denied = await returning.post(
            "/api/delete?location=archive", json={"path": "note.txt"}
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(
            (await returning.get(FILES + "?location=team")).status_code, 400
        )

        other, second = await self.member("second")
        self.assertEqual(second["name"], profile["name"])
        self.assertEqual(second["locations"], [])
        self.assertNotEqual((await self.account("second"))["id"], original["id"])
        direct = await other.get(FILES, params={"location": folder})
        self.assertEqual(direct.status_code, 400)

    async def test_matching_local_username_never_links_or_inherits_its_grants(self):
        local = {
            "username": "Casey.1",
            "password": secrets.token_urlsafe(24),
            "grants": [FOLDER],
            "enabled": True,
        }
        self.assertEqual((await self.admin.post(USERS, json=local)).status_code, 200)
        claims = {"sub": "first", "preferred_username": local["username"]}
        self.provider.finish.return_value = claims, None
        client = await self.client(self.app)
        result = await client.get("/auth/callback")
        self.assertEqual(result.headers["location"], "/")
        profile = (await client.get(SESSION)).json()
        self.assertFalse(profile["local"])
        self.assertEqual(profile["locations"], [])
        registered = await self.account()
        self.assertEqual(registered["username"], local["username"])
        users = (await self.admin.get(USERS)).json()["users"]
        (existing,) = [user for user in users if user["id"] != registered["id"]]
        self.assertEqual(existing["grants"], [FOLDER])

    async def test_share_requiring_a_grant_excludes_global_roles(self):
        self.app = self.make(
            "both",
            OIDC_AUTO_REGISTER="true",
            FILE_LOCATIONS=json.dumps([{**TEAM, "require_grant": True}]),
        )
        self.admin = await self.client(self.app)
        await self.login(self.admin)
        target = FILES + "?location=team"
        self.assertEqual((await self.admin.get(target)).status_code, 200)
        for subject in ("reader", "writer", "first"):
            member, profile = await self.member(subject)
            self.assertNotIn("team", [item["id"] for item in profile["locations"]])
            self.assertEqual((await member.get(target)).status_code, 400)
        grant = {**SHARE, "writable": True}
        self.assertEqual(
            (await self.edit(await self.account(), grants=[grant])).status_code, 200
        )
        approved, profile = await self.member()
        self.assertEqual(profile["locations"], [TEAM])
        saved = await approved.post(
            "/api/upload?location=team&path=test", content=b"ok"
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual((self.shares / "team/test").read_bytes(), b"ok")
        # A stricter mount policy overrides even a previously saved grant.
        await self.restart()
        restricted, profile = await self.member()
        self.assertEqual(profile["locations"], [])
        self.assertEqual((await restricted.get(target)).status_code, 400)

    async def test_disabled_subject_stays_disabled_until_removed(self):
        await self.member()
        granted = await self.edit(await self.account(), grants=[FOLDER])
        self.assertEqual(granted.status_code, 200)
        member, _ = await self.member()
        original = await self.account()
        disabled = await self.edit(original, enabled=False)
        self.assertEqual(disabled.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        denied = await member.get("/auth/callback")
        self.assertEqual(denied.headers["location"], "/?signin=failed")
        self.assertEqual((await member.get(FILES)).status_code, 401)
        current = await self.account()
        self.assertFalse(current["enabled"])
        self.assertEqual(current["id"], original["id"])
        key = {"id": current["id"], "revision": current["revision"]}
        self.assertEqual((await self.admin.post(DELETE, json=key)).status_code, 200)
        _, new_profile = await self.member()
        self.assertEqual(new_profile["locations"], [])
        self.assertNotEqual((await self.account())["id"], original["id"])

    async def test_issuer_client_and_subject_are_separate_identity_boundaries(self):
        await self.member()
        original = await self.account()
        self.assertEqual((await self.edit(original, grants=[FOLDER])).status_code, 200)
        for issuer, client_id, subject in (
            ("https://id.example", "files", "First"),
            ("https://other.example", "files", "first"),
            ("https://id.example", "other", "first"),
        ):
            with self.subTest(issuer=issuer, client_id=client_id, subject=subject):
                self.provider.issuer, self.provider.client_id = issuer, client_id
                await self.restart()
                _, profile = await self.member(subject)
                self.assertEqual(profile["locations"], [])
        users = (await self.admin.get(USERS)).json()["users"]
        self.assertEqual(len({user["id"] for user in users}), 4)

    async def test_closing_registration_keeps_existing_grants_and_denies_new_people(
        self,
    ):
        await self.member()
        original = await self.account()
        self.assertEqual((await self.edit(original, grants=[FOLDER])).status_code, 200)
        self.app = self.make("both", OIDC_WRITERS="[]", OIDC_READERS="[]")
        _, profile = await self.member()
        self.assertEqual([loc["kind"] for loc in profile["locations"]], ["folder"])
        stranger = await self.client(self.app)
        self.provider.finish.return_value = ({"sub": "stranger"}, None)
        result = await stranger.get("/auth/callback")
        self.assertEqual(result.headers["location"], "/?signin=failed")

    async def test_registered_account_never_inherits_global_role_or_bypasses_disable(
        self,
    ):
        await self.member()
        self.app = self.make("both", OIDC_WRITERS='["first"]')
        member, profile = await self.member()
        self.assertEqual(profile["locations"], [])
        self.admin = await self.client(self.app)
        await self.login(self.admin)
        result = await self.edit(await self.account(), enabled=False)
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await member.get(FILES)).status_code, 401)
        denied = await member.get("/auth/callback")
        self.assertEqual(denied.headers["location"], "/?signin=failed")
