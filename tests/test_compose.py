"""Resolve the actual Compose files using synthetic settings, without a daemon."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


class StorageConfigTests(unittest.TestCase):
    def resolve(self, settings: str):
        env = os.environ.copy()
        for name in ("DATA_DIR", "DATA_VOLUME", "COMPOSE_FILE"):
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
        self.assertEqual(set(model["services"]), {"filebrowser", "scan"})
        web = model["services"]["filebrowser"]
        worker = model["services"]["scan"]
        self.assertEqual([v["target"] for v in worker["volumes"]], ["/run/scan"])
        self.assertNotIn("DATA_VOLUME", web["environment"])
        self.assertNotIn("DATA_DIR", web["environment"])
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
