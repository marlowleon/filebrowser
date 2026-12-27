"""Resolve the actual Compose files using synthetic settings, without a daemon."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


class StorageConfigTests(unittest.TestCase):
    def resolve(self, settings: str, *, extra: bool = False):
        env = os.environ.copy()
        for name in (
            "DATA_DIR",
            "DATA_VOLUME",
            "COMPOSE_FILE",
            "LOCATIONS_DIR",
            "FILE_LOCATIONS",
        ):
            env.pop(name, None)
        with TemporaryDirectory() as directory:
            config = Path(directory) / "test.env"
            config.write_text(
                "APP_URL=https://localhost:5555\nAUTH_MODE=local\n" + settings
            )
            model = json.loads(
                subprocess.check_output(
                    [
                        "docker",
                        "compose",
                        "--env-file",
                        str(config),
                        "config",
                        "--format",
                        "json",
                    ],
                    cwd=ROOT,
                    env=env,
                )
            )
        self.assertEqual(set(model["services"]), {"filebrowser", "scan", "preview"})
        web = model["services"]["filebrowser"]
        worker = model["services"]["scan"]
        preview = model["services"]["preview"]
        self.assertEqual(preview["network_mode"], "none")
        self.assertTrue(preview["read_only"])
        self.assertFalse(preview.get("environment"))
        (socket,) = preview["volumes"]
        self.assertEqual(socket["target"], "/run/preview")
        self.assertEqual(socket["source"], str(ROOT / "private/preview"))
        (client,) = [v for v in web["volumes"] if v["target"] == "/run/preview"]
        self.assertEqual(client["source"], socket["source"])
        self.assertTrue(client["read_only"])
        self.assertEqual([v["target"] for v in worker["volumes"]], ["/run/scan"])
        self.assertNotIn("DATA_VOLUME", web["environment"])
        self.assertNotIn("DATA_DIR", web["environment"])
        self.assertNotIn("LOCATIONS_DIR", web["environment"])
        self.assertNotIn("FILE_LOCATIONS", worker.get("environment", {}))
        shares = [v for v in web["volumes"] if v["target"] == "/shares"]
        if extra:
            (share,) = shares
            self.assertEqual(share["type"], "bind")
            self.assertEqual(share["source"], "/srv/extra roots")
            self.assertEqual(share["bind"]["propagation"], "rslave")
            self.assertFalse(share["bind"].get("create_host_path", False))
            self.assertEqual(
                json.loads(web["environment"]["FILE_LOCATIONS"]),
                [{"id": "archive", "label": "Archive"}],
            )
        else:
            self.assertEqual(shares, [])
            self.assertEqual(web["environment"]["FILE_LOCATIONS"], "[]")
        (mount,) = [v for v in web["volumes"] if v["target"] == "/files"]
        return mount, model.get("volumes", {})

    def test_folders_and_mounts(self):
        cases = [
            ("", ROOT / "files"),
            ("DATA_DIR=./local", ROOT / "local"),
            (
                "DATA_DIR='/mnt/share/Team files'\nDATA_VOLUME=",
                Path("/mnt/share/Team files"),
            ),
        ]
        for settings, expected in cases:
            with self.subTest(settings=settings):
                mount, volumes = self.resolve(settings)
                self.assertEqual(volumes, {})
                self.assertEqual(mount["type"], "bind")
                self.assertEqual(mount["source"], str(expected))
                self.assertFalse(mount.get("bind", {}).get("create_host_path", False))

    def test_external_volume_overrides_folder_without_seeding(self):
        mount, volumes = self.resolve("DATA_DIR=/ignored\nDATA_VOLUME=documents-prod")
        self.assertEqual(mount["type"], "volume")
        self.assertTrue(mount["volume"]["nocopy"])
        volume = volumes[mount["source"]]
        self.assertTrue(volume["external"])
        self.assertEqual(volume["name"], "documents-prod")

    def test_extra_locations_keep_both_primary_storage_options(self):
        extra = """LOCATIONS_DIR='/srv/extra roots'
FILE_LOCATIONS='[{"id":"archive","label":"Archive"}]'
"""
        mount, volumes = self.resolve(extra + "DATA_DIR=/srv/files", extra=True)
        self.assertEqual(mount["source"], "/srv/files")
        self.assertEqual(volumes, {})
        mount, volumes = self.resolve(extra + "DATA_VOLUME=team", extra=True)
        self.assertTrue(mount["volume"]["nocopy"])
        self.assertEqual(volumes[mount["source"]]["name"], "team")
