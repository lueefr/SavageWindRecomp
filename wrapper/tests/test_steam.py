"""Synthetic Steam shortcut tests; no Steam client or game download is required."""
import os
from pathlib import Path
import shutil
import shlex
import tempfile
import unittest
from unittest import mock

from wrapper import steam


class BinaryVdfTests(unittest.TestCase):
    def test_round_trip_preserves_existing_shortcuts_and_nested_tags(self):
        document = {"shortcuts": {
            "0": {
                "appid": -123456,
                "AppName": "Other Game",
                "Exe": '"/opt/other/game"',
                "StartDir": '"/opt/other"',
                "LaunchOptions": "--fullscreen",
                "LastPlayTime": 12,
                "tags": {"0": "RPG", "1": "Favorites"},
                "unknown-field": "keep me",
            },
        }}
        encoded = steam.serialize_shortcuts(document)
        self.assertEqual(steam.parse_shortcuts(encoded), document)

    def test_rejects_truncated_or_non_shortcuts_vdf(self):
        with self.assertRaises(steam.SteamError):
            steam.parse_shortcuts(b"")
        with self.assertRaises(steam.SteamError):
            steam.parse_shortcuts(b"\x00wrong\x00\x08")


class SteamDiscoveryTests(unittest.TestCase):
    def test_finds_native_flatpak_and_multiple_profiles(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            native = home / ".local/share/Steam"
            flatpak = home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"
            for root, profiles in ((native, ("111", "222")), (flatpak, ("333",))):
                (root / "steamapps").mkdir(parents=True)
                for user_id in profiles:
                    (root / "userdata" / user_id / "config").mkdir(parents=True)
            targets = steam.steam_targets(home=home, env={})
            self.assertEqual(
                {(item.root, item.user_id) for item in targets},
                {(native.resolve(), "111"), (native.resolve(), "222"),
                 (flatpak.resolve(), "333")})

    def test_symlink_aliases_do_not_duplicate_the_same_installation(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            steam_root = home / "Steam"
            (steam_root / "steamapps").mkdir(parents=True)
            (steam_root / "userdata/123/config").mkdir(parents=True)
            (home / ".steam").mkdir()
            (home / ".steam/steam").symlink_to(steam_root)
            targets = steam.steam_targets(home=home, env={"STEAM_DIR": str(steam_root)})
            self.assertEqual(len(targets), 1)

    def test_running_steam_process_is_detected(self):
        with tempfile.TemporaryDirectory() as folder:
            proc = Path(folder) / "1234"
            proc.mkdir()
            (proc / "comm").write_text("steamwebhelper\n", encoding="utf-8")
            self.assertTrue(steam.steam_running(Path(folder)))

    def test_closed_steam_is_not_detected(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertFalse(steam.steam_running(Path(folder)))


class AddGameToSteamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "Savage Wind"
        game = self.root / "root"
        (game / "exefs").mkdir(parents=True)
        (game / "romfs").mkdir()
        (game / "exefs/main").write_bytes(b"NSO0")
        (game / "exefs/main.npdm").write_bytes(b"META")
        data = self.root / "game"
        data.mkdir()
        (data / "swgame.so").write_bytes(b"native game library")
        (data / "swgame.so.id").write_text("test-build-id", encoding="ascii")
        self.runtime = self.root / "SavageWind-official.AppImage"
        self.runtime.write_bytes(b"\x7fELF" + b"x" * 128)
        self.runtime.chmod(0o755)
        steam_root = base / "Steam"
        (steam_root / "steamapps").mkdir(parents=True)
        self.target = steam.SteamTarget(steam_root, "76561198000000000")

    def add_shortcut(self):
        with mock.patch.object(steam, "steam_running", return_value=False):
            with mock.patch.object(steam, "installed_runtime", return_value=self.runtime):
                return steam.add_game_to_steam(self.root, self.target)

    def test_adds_direct_game_mode_entry_and_preserves_other_games(self):
        existing = {"shortcuts": {
            "0": {
                "appid": -123,
                "AppName": "Another game",
                "Exe": '"/opt/another"',
                "StartDir": '"/opt"',
                "LaunchOptions": "",
                "tags": {"0": "RPG"},
            },
        }}
        path = self.target.shortcuts
        path.parent.mkdir(parents=True)
        path.write_bytes(steam.serialize_shortcuts(existing))
        result = self.add_shortcut()
        saved = steam.parse_shortcuts(path.read_bytes())["shortcuts"]
        self.assertFalse(result.already_added)
        self.assertEqual(len(saved), 2)
        game_entry = saved["1"]
        self.assertEqual(game_entry["AppName"], "Savage Wind")
        self.assertEqual(game_entry["Exe"], f'"{shutil.which("env")}"')
        options = shlex.split(game_entry["LaunchOptions"])
        self.assertIn("--play", options)
        self.assertIn(str(self.runtime), options)
        self.assertEqual(options[options.index("--play") + 1], str(self.root / "root"))
        self.assertNotIn("--config", options)
        self.assertEqual(saved["0"]["AppName"], "Another game")
        self.assertEqual(saved["0"]["tags"], {"0": "RPG"})
        self.assertTrue(any(path.parent.glob("shortcuts.vdf.savagewind-*.bak")))

    def test_repeated_add_is_idempotent_and_does_not_create_more_backups(self):
        first = self.add_shortcut()
        backups_before = list(self.target.shortcuts.parent.glob("shortcuts.vdf.savagewind-*.bak"))
        second = self.add_shortcut()
        backups_after = list(self.target.shortcuts.parent.glob("shortcuts.vdf.savagewind-*.bak"))
        saved = steam.parse_shortcuts(self.target.shortcuts.read_bytes())["shortcuts"]
        self.assertFalse(first.already_added)
        self.assertTrue(second.already_added)
        self.assertEqual(backups_after, backups_before)
        self.assertEqual(len(saved), 1)

    def test_normalizes_steam_field_casing_on_update(self):
        self.add_shortcut()
        path = self.target.shortcuts
        document = steam.parse_shortcuts(path.read_bytes())
        entry = document["shortcuts"]["0"]
        entry["appname"] = entry.pop("AppName")
        entry["exe"] = entry.pop("Exe")
        path.write_bytes(steam.serialize_shortcuts(document))
        result = self.add_shortcut()
        saved = steam.parse_shortcuts(path.read_bytes())["shortcuts"]["0"]
        self.assertTrue(result.already_added)
        self.assertEqual(saved["AppName"], "Savage Wind")
        self.assertNotIn("appname", saved)
        self.assertNotIn("exe", saved)

    def test_open_steam_prevents_any_shortcut_write(self):
        with mock.patch.object(steam, "steam_running", return_value=True):
            with self.assertRaises(steam.SteamRunningError):
                steam.add_game_to_steam(self.root, self.target)
        self.assertFalse(self.target.shortcuts.exists())

    def test_corrupt_shortcuts_file_is_never_overwritten(self):
        path = self.target.shortcuts
        path.parent.mkdir(parents=True)
        original = b"not a binary VDF"
        path.write_bytes(original)
        with mock.patch.object(steam, "steam_running", return_value=False):
            with mock.patch.object(steam, "installed_runtime", return_value=self.runtime):
                with self.assertRaises(steam.SteamError):
                    steam.add_game_to_steam(self.root, self.target)
        self.assertEqual(path.read_bytes(), original)

    def test_requires_native_game_code(self):
        (self.root / "game/swgame.so").unlink()
        with mock.patch.object(steam, "steam_running", return_value=False):
            with self.assertRaisesRegex(steam.SteamError, "código nativo"):
                steam.add_game_to_steam(self.root, self.target)


if __name__ == "__main__":
    unittest.main()
