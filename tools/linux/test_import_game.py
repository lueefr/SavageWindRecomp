#!/usr/bin/env python3
"""No-game-data regression tests for the Linux NSP import helper."""
import hashlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import import_game
from cnmt import parse_cnmt


def example_romfs(path, name="test.txt", contents=b"hello"):
    """Generate the smallest valid synthetic RomFS tables and payload."""
    filename = name.encode("utf-8")
    header = struct.pack("<10Q", 0x50, 0, 0, 0x80, 0x18, 0, 0,
                         0xA0, 0x20 + len(filename), 0x100)
    root = struct.pack("<6I", 0, 0xffffffff, 0xffffffff, 0, 0xffffffff, 0)
    entry = struct.pack("<IIQQII", 0, 0xffffffff, 0, len(contents), 0xffffffff, len(filename))
    image = bytearray(0x100 + len(contents))
    image[:len(header)] = header
    image[0x80:0x80 + len(root)] = root
    image[0xa0:0xa0 + len(entry) + len(filename)] = entry + filename
    image[0x100:] = contents
    path.write_bytes(image)


def make_cnmt(title_id, version, meta_type, application_id=None, contents=()):
    """Build an authenticated CNMT fixture with the real 0x38-byte content rows."""
    type_ids = {"Application": 0x80, "Patch": 0x81, "AddOnContent": 0x82}
    type_id = type_ids[meta_type]
    if meta_type == "Application":
        extended = struct.pack("<QII", 0, 0, 0)
    elif meta_type == "Patch":
        extended = struct.pack("<QIIQ", int(application_id, 16), 0, 0, 0)
    else:
        extended = struct.pack("<QIB3sQ", int(application_id, 16), 0, 0, b"\\0" * 3, 0)
    header = bytearray(0x20)
    struct.pack_into("<QIB", header, 0, int(title_id, 16), version, type_id)
    struct.pack_into("<HHH", header, 0x0E, len(extended), len(contents), 0)
    rows = bytearray()
    for content_id, content_type in contents:
        rows.extend(b"\\0" * 0x20)
        rows.extend(bytes.fromhex(content_id))
        rows.extend(b"\\0" * 6)
        rows.extend((content_type, 0))
    payload = bytes(header) + extended + bytes(rows)
    return payload + hashlib.sha256(payload).digest()


def fake_package(name, *cnmts):
    return {"path": Path(name), "cnmts": list(cnmts)}


def hfs0(entries):
    """Build a minimal HFS0 partition for exercising the XCI secure-partition parser."""
    strings = bytearray()
    rows = bytearray()
    payload = bytearray()
    for name, content in entries:
        name_offset = len(strings)
        strings.extend(name.encode("utf-8") + b"\\0")
        row = bytearray(0x40)
        struct.pack_into("<QQI", row, 0, len(payload), len(content), name_offset)
        rows.extend(row)
        payload.extend(content)
    header = b"HFS0" + struct.pack("<III", len(entries), len(strings), 0)
    return header + rows + strings + payload


class CnmtSelectionTests(unittest.TestCase):
    def test_cnmt_parser_reads_application_patch_and_addon(self):
        app = parse_cnmt(make_cnmt(
            import_game.BASE_ID, 0, "Application", contents=[("a" * 32, 0)]))
        patch = parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID, [("b" * 32, 0)]))
        addon = parse_cnmt(make_cnmt(
            "01007EF00011F001", 196608, "AddOnContent",
            import_game.BASE_ID, [("c" * 32, 4)]))
        self.assertEqual((app["type"], app["title_id"]), ("Application", import_game.BASE_ID))
        self.assertEqual((patch["type"], patch["application_id"]),
                         ("Patch", import_game.BASE_ID))
        self.assertEqual((addon["type"], addon["title_id"]), ("AddOnContent", "01007EF00011F001"))
        self.assertEqual(patch["contents"][0]["content_type_name"], "Program")
        self.assertEqual(addon["contents"][0]["content_type_name"], "Data")

    def test_cnmt_digest_mismatch_is_rejected(self):
        data = bytearray(make_cnmt(import_game.BASE_ID, 0, "Application"))
        data[0x08] ^= 1
        with self.assertRaisesRegex(ValueError, "SHA-256 digest mismatch"):
            parse_cnmt(bytes(data), "invalid fixture")

    def test_xci_base_application_with_external_nsp_patch(self):
        base = fake_package("base.xci", parse_cnmt(make_cnmt(
            import_game.BASE_ID, 0, "Application", contents=[("a" * 32, 0)])))
        update = fake_package("update.nsp", parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID, [("b" * 32, 0)])))
        base_title, patch, patch_package, addons = import_game.resolve_titles(base, update)
        self.assertEqual(base_title["type"], "Application")
        self.assertEqual(patch["version"], import_game.REQUIRED_PATCH_VERSION)
        self.assertIs(patch_package, update)
        self.assertEqual(addons, {})

    def test_super_xci_uses_newer_external_patch_and_keeps_dlc_separate(self):
        old_patch = parse_cnmt(make_cnmt(
            import_game.PATCH_ID, 655360, "Patch", import_game.BASE_ID,
            [("b" * 32, 0)]))
        app = parse_cnmt(make_cnmt(
            import_game.BASE_ID, 0, "Application", contents=[("a" * 32, 0)]))
        dlc1 = parse_cnmt(make_cnmt(
            "01007EF00011F001", 196608, "AddOnContent", import_game.BASE_ID,
            [("c" * 32, 4)]))
        dlc2 = parse_cnmt(make_cnmt(
            "01007EF00011F002", 196608, "AddOnContent", import_game.BASE_ID,
            [("d" * 32, 4)]))
        base = fake_package("super-xci.xci", app, old_patch, dlc1, dlc2)
        newer = parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID, [("e" * 32, 0)]))
        external = fake_package("update-1.9.0.nsp", newer)
        _, selected, selected_package, addons = import_game.resolve_titles(base, external)
        self.assertEqual(selected["version"], import_game.REQUIRED_PATCH_VERSION)
        self.assertIs(selected_package, external)
        self.assertEqual(set(addons), {1, 2})
        self.assertIs(addons[1][0], dlc1)
        self.assertIs(addons[2][0], dlc2)

    def test_embedded_required_patch_is_used_without_external_update(self):
        app = parse_cnmt(make_cnmt(import_game.BASE_ID, 0, "Application"))
        patch = parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID))
        base = fake_package("super-xci.xci", app, patch)
        _, selected, selected_package, _ = import_game.resolve_titles(base)
        self.assertIs(selected, patch)
        self.assertIs(selected_package, base)

    def test_standalone_dlc_packages_are_assigned_to_separate_aoc_folders(self):
        app = parse_cnmt(make_cnmt(import_game.BASE_ID, 0, "Application"))
        patch = parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID))
        dlc1_title = parse_cnmt(make_cnmt(
            "01007EF00011F001", 196608, "AddOnContent", import_game.BASE_ID,
            [("c" * 32, 4)]))
        dlc2_title = parse_cnmt(make_cnmt(
            "01007EF00011F002", 196608, "AddOnContent", import_game.BASE_ID,
            [("d" * 32, 4)]))
        base = fake_package("base.xci", app)
        update = fake_package("update.nsp", patch)
        dlc1 = fake_package("master-trials.nsp", dlc1_title)
        dlc2 = fake_package("champions-ballad.nsp", dlc2_title)
        _, _, _, addons = import_game.resolve_titles(base, update, [dlc1, dlc2])
        self.assertIs(addons[1][0], dlc1_title)
        self.assertIs(addons[1][1], dlc1)
        self.assertIs(addons[2][0], dlc2_title)
        self.assertIs(addons[2][1], dlc2)

    def test_non_botw_file_passed_as_dlc_is_rejected(self):
        app = parse_cnmt(make_cnmt(import_game.BASE_ID, 0, "Application"))
        patch = parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID))
        wrong = parse_cnmt(make_cnmt(
            "0100000000000000", 196608, "AddOnContent", import_game.BASE_ID))
        base = fake_package("base.xci", app)
        update = fake_package("update.nsp", patch)
        dlc = fake_package("wrong-game.nsp", wrong)
        with self.assertRaisesRegex(ValueError, "no supported BOTW AddOnContent CNMT"):
            import_game.resolve_titles(base, update, [dlc])

    def test_update_only_or_dlc_only_package_is_rejected_as_base(self):
        update_only = fake_package("update.nsp", parse_cnmt(make_cnmt(
            import_game.PATCH_ID, import_game.REQUIRED_PATCH_VERSION, "Patch",
            import_game.BASE_ID)))
        dlc_only = fake_package("dlc.nsp", parse_cnmt(make_cnmt(
            "01007EF00011F001", 196608, "AddOnContent", import_game.BASE_ID)))
        for package in (update_only, dlc_only):
            with self.subTest(path=package["path"]), self.assertRaisesRegex(
                    ValueError, "does not contain the BOTW Application CNMT"):
                import_game.resolve_titles(package)


class ImportTest(unittest.TestCase):
    def test_xci_secure_partition_is_enumerated(self):
        from nsp_vendor import extract_exefs
        content_name = "0123456789abcdef0123456789abcdef.nca"
        secure = hfs0([(content_name, b"synthetic NCA payload")])
        root = hfs0([("secure", secure)])
        header = bytearray(0x138)
        header[0x100:0x104] = b"HEAD"
        struct.pack_into("<Q", header, 0x130, len(header))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "combined.xci"
            path.write_bytes(bytes(header) + root)
            with path.open("rb") as source:
                kind, entries = extract_exefs.container_entries(source, path.stat().st_size)
                self.assertEqual(kind, "xci")
                self.assertEqual([name for name, _, _ in entries], [content_name])
                source.seek(entries[0][1])
                self.assertEqual(source.read(entries[0][2]), b"synthetic NCA payload")

    def test_materialize(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            src, dest = work / "demo.romfs", work / "expanded"
            example_romfs(src)
            import_game.materialize(src, dest)
            self.assertEqual((dest / "test.txt").read_bytes(), b"hello")

    def test_path_traversal_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            image = work / "demo.romfs"
            image.write_bytes(b"hello")
            with patch.object(import_game, "index_romfs", return_value=[
                dict(path="../escape.txt", offset=0, size=5)
            ]):
                with self.assertRaisesRegex(ValueError, "Unsafe RomFS path"):
                    import_game.materialize(image, work / "output")
            self.assertFalse((work / "escape.txt").exists())

    def test_game_ids(self):
        from nsp_vendor import extract_exefs
        section = bytearray(0xC00)
        section[0x404] = 4
        for title in ("01007EF00011E000", "01007EF00011E800"):
            record = {"content_type": 0, "title_id": title}
            selected, _ = extract_exefs.program_nca([(record, section)], update=True)
            self.assertIs(selected, record)
        with self.assertRaisesRegex(ValueError, "another game"):
            extract_exefs.program_nca([({"content_type": 0, "title_id": "0000000000000000"}, section)], update=True)

    def test_materialize_progress(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            image = work / "demo.romfs"
            example_romfs(image)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                import_game.materialize(image, work / "expanded")
            self.assertIn("RomFS file 1/1:", output.getvalue())
            self.assertIn("Extracted 1 RomFS files.", output.getvalue())
            self.assertIn("RomFS file 1/1: test.txt (5 bytes)", output.getvalue())

    def test_missing_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            with self.assertRaisesRegex(ValueError, "File not found"):
                import_game.import_game(work / "base.nsp", work / "update.nsp",
                                        work / "prod.keys", work / "hactool",
                                        work / "stage")


if __name__ == "__main__":
    unittest.main()
