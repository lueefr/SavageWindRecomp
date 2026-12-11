#!/usr/bin/env python3
"""Import BOTW base, patch and optional DLC from Nintendo Switch NSP/XCI packages.

Only local, user-supplied packages and keys are read. Every CNMT is authenticated
and its Content IDs, rather than NCA header title IDs or filenames, select NCAs.
"""
import argparse
import hashlib
import io
import json
import os
import platform
import re
import selectors
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent / "nsp_vendor"))
import extract_exefs as ex  # noqa: E402
from cnmt import parse_cnmt  # noqa: E402
from extract_romfs import index_romfs  # noqa: E402
from extract_update_romfs import hactool_prod_keys  # noqa: E402

BASE_ID = "01007EF00011E000"
PATCH_ID = "01007EF00011E800"
DLC_IDS = {
    "01007EF00011F001": 1,
    "01007EF00011F002": 2,
}
# The portable upstream game-files page currently requires BOTW 1.9.0.
REQUIRED_PATCH_VERSION = 1_114_112
UNSIGNED = re.compile(r"\\s*(?:Fixed-Key Signature|NPDM Signature) \\(FAIL\\)")
FAILURE = re.compile(r"\\(FAIL\\)|\\(INVALID\\)|Failed to|Error:")
KEY_VALUE = re.compile(r"(?i)(\\b(?:key|titlekey|title key)\\s*[=(]\\s*)[0-9a-f]{32,}")


def progress(message):
    print(message, flush=True)


def copy_nca(source, offset, size, target, label):
    """Copy an NCA while reporting real byte progress at bounded intervals."""
    done = 0
    last_notice = 0.0
    with Path(source).open("rb") as src, Path(target).open("wb") as dst:
        src.seek(offset)
        while done < size:
            block = src.read(min(8 << 20, size - done))
            ex.require(bool(block), "Truncated NCA")
            dst.write(block)
            done += len(block)
            now = time.monotonic()
            if now - last_notice >= 1.0 or done == size:
                progress(f"NCA progress {label} {done}/{size}")
                last_notice = now


def nca_pfs0_files(stream, record, header, keys, tickets):
    """Decrypt and hash-check a PFS0 section, returning its bounded file payloads."""
    ctr_key = ex.nca_ctr_key(header, keys, tickets)
    for index in range(4):
        start, end = __import__("struct").unpack_from("<II", header, 0x240 + 16 * index)
        if not start:
            continue
        fs = header[0x400 + index * 512:0x600 + index * 512]
        if fs[2:5] != bytes((1, 2, 3)):
            continue
        ex.require(hashlib.sha256(fs).digest() ==
                   header[0x280 + index * 32:0x2A0 + index * 32],
                   "NCA FS header hash mismatch")
        block_size, levels = __import__("struct").unpack_from("<II", fs, 0x28)
        hash_offset, hash_size, pfs_offset, pfs_size = __import__("struct").unpack_from(
            "<QQQQ", fs, 0x30)
        section_start = start * 512
        section_size = (end - start) * 512
        ex.require(levels == 2 and block_size > 0 and pfs_size <= 512 * 1024 * 1024,
                   "Unsupported or oversized CNMT PFS0 section")

        def section_read(relative, size):
            ex.require(relative >= 0 and relative + size <= section_size,
                       "CNMT section read out of bounds")
            absolute = section_start + relative
            aligned = absolute & ~15
            skip = absolute - aligned
            iv = fs[0x140:0x148][::-1] + (aligned // 16).to_bytes(8, "big")
            encrypted = ex.read_at(stream, ex.record_offset(record) + aligned, size + skip)
            return ex.decrypt(ctr_key, __import__("cryptography.hazmat.primitives.ciphers",
                                                   fromlist=["modes"]).modes.CTR(iv),
                              encrypted)[skip:]

        hashes = section_read(hash_offset, hash_size)
        ex.require(hashlib.sha256(hashes).digest() == fs[8:40],
                   "CNMT PFS0 hash-table mismatch")
        pfs = section_read(pfs_offset, pfs_size)
        for block, position in enumerate(range(0, pfs_size, block_size)):
            expected = hashes[block * 32:(block + 1) * 32]
            ex.require(len(expected) == 32 and
                       hashlib.sha256(pfs[position:position + block_size]).digest() == expected,
                       f"CNMT PFS0 block hash mismatch: {block}")
        entries = ex.partition_entries(io.BytesIO(pfs), 0, len(pfs))
        return [(name, pfs[offset:offset + size]) for name, offset, size in entries]
    return []


def inspect_package(path, keys, label):
    """Inventory every NCA and every authenticated CNMT inside NSP or XCI secure."""
    path = Path(path).expanduser().resolve()
    with path.open("rb") as stream:
        kind, entries = ex.container_entries(stream, path.stat().st_size)
        tickets = ex.common_tickets(stream, entries)
        records = ex.nca_inventory(stream, entries, keys)
        cnmts = []
        for record, header in records:
            if record["content_type"] != 1:
                continue
            metadata_files = nca_pfs0_files(stream, record, header, keys, tickets)
            for filename, payload in metadata_files:
                if not filename.lower().endswith(".cnmt"):
                    continue
                parsed = parse_cnmt(payload, f"{path.name}:{record['name']}:{filename}")
                parsed["meta_nca"] = record["name"]
                cnmts.append(parsed)

    progress(f"Package {label}: {path} ({kind.upper()}, {path.stat().st_size} bytes)")
    progress(f"Package {label}: {len(entries)} container entries, "
             f"{len(records)} NCA files, {len(cnmts)} CNMT records.")
    for record, _ in records:
        progress(f"NCA {record['name']}: header TitleID={record['title_id']}, "
                 f"type={record['content_type']}, size={record['size']} bytes.")
    ex.require(bool(cnmts), f"{label} package has no readable CNMT metadata.")
    by_id = {record["name"][:-4].lower(): record for record, _ in records
             if record["name"].lower().endswith(".nca")}
    package = {
        "path": path,
        "kind": kind,
        "entries": entries,
        "tickets": tickets,
        "records": records,
        "cnmts": cnmts,
        "by_id": by_id,
        "headers": {record["name"][:-4].lower(): header
                    for record, header in records
                    if record["name"].lower().endswith(".nca")},
    }
    for item in cnmts:
        try:
            display = display_version(package, item, keys)
        except Exception as error:
            display = f"unavailable ({type(error).__name__}: {error})"
        item["display_version"] = display
        progress(f"CNMT {item['source']}: TitleID={item['title_id']}, "
                 f"type={item['type']} (0x{item['type_id']:02X}), "
                 f"version={item['version']} (v{item['version']}), "
                 f"display version={display}, ApplicationId={item['application_id']}, "
                 f"MetaNCA={item['meta_nca']}, contents={item['content_count']}.")
        for content in item["contents"]:
            linked = by_id.get(content["content_id"])
            progress(f"  ContentId={content['content_id']} "
                     f"type={content['content_type_name']} "
                     f"nca={linked['name'] if linked else 'NOT FOUND'}"
                     f"{' header-type=' + str(linked['content_type']) if linked else ''}.")
    return package


def title_candidates(package, title_id, kind):
    if package is None:
        return []
    return [item for item in package["cnmts"]
            if item["title_id"] == title_id and item["type"] == kind
            and item["application_id"] == BASE_ID]


def resolve_titles(base_package, update_package=None, dlc_packages=()):
    """Choose Base, newest compatible Patch and latest available DLCs."""
    base_candidates = [item for item in base_package["cnmts"]
                       if item["title_id"] == BASE_ID and item["type"] == "Application"]
    ex.require(bool(base_candidates),
               f"Base package does not contain the BOTW Application CNMT {BASE_ID}; "
               "an Update-only or DLC-only package cannot be used as Base.")
    base_title = max(base_candidates, key=lambda item: item["version"])

    patches = [(item, base_package, "embedded XCI/NSP") for item in
               title_candidates(base_package, PATCH_ID, "Patch")]
    if update_package is not None:
        external = title_candidates(update_package, PATCH_ID, "Patch")
        ex.require(bool(external),
                   f"External Update package has no BOTW Patch CNMT {PATCH_ID}.")
        patches.extend((item, update_package, "external Update") for item in external)
    ex.require(bool(patches),
               "No BOTW Patch CNMT was found. Select an Update package or a Base XCI "
               "that contains the required update.")

    # A newer embedded Patch remains preferable to an older external one; for equal
    # versions the explicitly selected external package wins deterministically.
    patch, patch_package, origin = max(
        patches, key=lambda item: (item[0]["version"], item[2] == "external Update"))
    ex.require(patch["version"] == REQUIRED_PATCH_VERSION,
               f"Selected BOTW update is CNMT v{patch['version']}; "
               f"this Savage Wind build requires v{REQUIRED_PATCH_VERSION} (1.9.0). "
               "Select the matching update package.")

    addons = {}
    packages = [(base_package, "Base package")]
    if update_package is not None and update_package is not base_package:
        packages.append((update_package, "external Update"))
    for index, package in enumerate(dlc_packages, 1):
        matches = [item for item in package["cnmts"]
                   if item["title_id"] in DLC_IDS
                   and item["type"] == "AddOnContent"
                   and item["application_id"] == BASE_ID]
        ex.require(bool(matches),
                   f"DLC package {package['path']} has no supported BOTW AddOnContent CNMT.")
        packages.append((package, f"DLC package {index}"))
    for package, source_name in packages:
        for item in package["cnmts"]:
            index = DLC_IDS.get(item["title_id"])
            if (index is None or item["type"] != "AddOnContent"
                    or item["application_id"] != BASE_ID):
                continue
            current = addons.get(index)
            preferred = source_name != "Base package"
            if current is None or (item["version"], preferred) > (
                    current[0]["version"], current[2] != "Base package"):
                addons[index] = (item, package, source_name)

    progress(f"Selected Base: {base_title['title_id']} Application "
             f"CNMT v{base_title['version']} from {base_package['path']}.")
    progress(f"Selected Update: {patch['title_id']} Patch CNMT "
             f"v{patch['version']} from {patch_package['path']} ({origin}).")
    selected_keys = {
        (base_title["title_id"], base_title["version"], id(base_package)),
        (patch["title_id"], patch["version"], id(patch_package)),
    }
    selected_keys.update(
        (item["title_id"], item["version"], id(package))
        for item, package, _source_name in addons.values())
    for package, package_label in packages:
        for item in package["cnmts"]:
            identity = (item["title_id"], item["version"], id(package))
            if identity in selected_keys:
                continue
            if item["title_id"] not in (BASE_ID, PATCH_ID, *DLC_IDS):
                reason = "Title ID does not belong to BOTW Base, Patch or supported DLC"
            elif item["type"] not in ("Application", "Patch", "AddOnContent"):
                reason = "unsupported CNMT content type"
            elif item["title_id"] == BASE_ID and item["type"] != "Application":
                reason = "Base Title ID is not an Application CNMT"
            elif item["title_id"] == PATCH_ID:
                reason = "superseded by a newer selected Patch or belongs to another Application"
            elif item["title_id"] in DLC_IDS and item["type"] != "AddOnContent":
                reason = "DLC Title ID is not an AddOnContent CNMT"
            else:
                reason = "AddOnContent is not associated with the BOTW Application"
            progress(f"Ignored {package_label} CNMT TitleID={item['title_id']} "
                     f"type={item['type']} version={item['version']}: {reason}.")
    for index in (1, 2):
        if index in addons:
            item, package, source_name = addons[index]
            progress(f"Selected DLC aoc{index}: {item['title_id']} "
                     f"AddOnContent CNMT v{item['version']} from {package['path']}.")
        else:
            progress(f"No AddOnContent {DLC_IDS_BY_INDEX[index]} found; "
                     f"aoc{index} will not be created.")
    return base_title, patch, patch_package, addons


DLC_IDS_BY_INDEX = {value: key for key, value in DLC_IDS.items()}


def selected_program(package, title):
    """Resolve the Program NCA strictly through the CNMT ContentId table."""
    programs = [content for content in title["contents"] if content["content_type"] == 0]
    ex.require(len(programs) == 1,
               f"{title['type']} CNMT {title['title_id']} must reference exactly one Program NCA")
    content_id = programs[0]["content_id"]
    record = package["by_id"].get(content_id)
    ex.require(record is not None,
               f"CNMT Program ContentId {content_id} is absent from {package['path']}.")
    ex.require(record["content_type"] == 0,
               f"CNMT Program ContentId {content_id} resolves to NCA type "
               f"{record['content_type']}, not Program.")
    return record, package["headers"][content_id], content_id


def display_version(package, title, keys):
    """Read NACP display version from the title's Control NCA when available."""
    for item in title["contents"]:
        if item["content_type"] != 2:
            continue
        record = package["by_id"].get(item["content_id"])
        if record is None:
            continue
        header = package["headers"][item["content_id"]]
        with package["path"].open("rb") as stream:
            for filename, payload in nca_pfs0_files(
                    stream, record, header, keys, package["tickets"]):
                if filename.lower().endswith(".nacp") and len(payload) >= 0x3070:
                    raw = payload[0x3060:0x3070].split(b"\0", 1)[0]
                    return raw.decode("ascii", "replace").strip() or "unavailable"
    return "not present in Control NCA"


def extract_code(source, keys_path, out, content_id):
    """Use the hash-verifying ExeFS extractor on the CNMT-selected Program NCA."""
    argv = sys.argv
    try:
        sys.argv = ["extract_exefs", str(source), "--keys", str(keys_path),
                    "--update", "--program-nca-id", content_id, "--output", str(out)]
        progress("In-process extractor: extract_exefs.main("
                 + shlex.join(sys.argv[1:]) + ")")
        ex.main()
    finally:
        sys.argv = argv
    ex.require((out / "main").is_file() and (out / "main.npdm").is_file(),
               "Incomplete update ExeFS: main and main.npdm are required")
    for entry in sorted(out.iterdir()):
        if entry.is_file():
            progress(f"Verified ExeFS file: {entry.name} ({entry.stat().st_size:,} bytes).")


def write_title_keys(tickets, target):
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        for rights, key in tickets.items():
            output.write(f"{rights.hex()} = {key.hex()}\n")


def run_hactool(command, environment, label):
    """Stream the complete merged stdout/stderr while recording command and duration."""
    progress(f"COMMAND [{label}]: {shlex.join(str(value) for value in command)}")
    progress(f"COMMAND [{label}]: stdout and stderr are captured continuously (merged).")
    started = time.monotonic()
    output = []
    process = subprocess.Popen(
        command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", bufsize=1)
    try:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.rstrip("\r\n")
            line = KEY_VALUE.sub(r"\1<redacted>", line)
            output.append(line)
            progress(f"[{label}] {line}")
        code = process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    elapsed = time.monotonic() - started
    progress(f"COMMAND RESULT [{label}]: exit code={code}; duration={elapsed:.3f}s; "
             f"output lines={len(output)}.")
    return code, "\n".join(output)


def merge(base, update, keys_path, hactool, target, base_info, update_info, tickets):
    """Merge the selected Base and Patch Program NCAs and verify all IVFC levels."""
    base_record, _ = base_info
    update_record, update_header = update_info
    sections = [i for i in range(4)
                if update_header[0x400 + i * 512 + 4] == 4]
    ex.require(len(sections) == 1, "Expected exactly one update BKTR section")
    progress(f"Update BKTR section: {sections[0]}.")
    with tempfile.TemporaryDirectory(prefix="sw-bktr-", dir=target.parent) as folder:
        work = Path(folder)
        title_keys = work / "title.keys"
        write_title_keys(tickets, title_keys)
        prod_keys = work / "hactool.keys"
        hactool_prod_keys(keys_path, prod_keys)
        base_nca, update_nca = work / "base.nca", work / "update.nca"
        progress("Copying the selected Base Program NCA...")
        copy_nca(base, ex.record_offset(base_record), base_record["size"], base_nca, "base")
        progress("Copying the selected Patch Program NCA...")
        copy_nca(update, ex.record_offset(update_record), update_record["size"],
                 update_nca, "update")
        progress("Merging the Patch RomFS and verifying hashes...")
        command = [str(hactool.resolve()), "-x", "-y", "--disablekeywarns", "--suppresskeys",
                   "-k", str(prod_keys), f"--basenca={base_nca}",
                   f"--section{sections[0]}={target}", str(update_nca)]
        environment = dict(os.environ, MNG_TITLE_KEYS=str(title_keys), HOME=str(work))
        code, output = run_hactool(command, environment, "BKTR merge")
        checked = "\n".join(line for line in output.splitlines() if not UNSIGNED.match(line))
        if code or FAILURE.search(checked):
            raise ValueError(f"hactool BKTR merge failed (exit code {code}).")
        for level in range(6):
            ex.require(bool(re.search(rf"Level {level} \\(GOOD\\)", output)),
                       f"hactool did not verify IVFC level {level}")
            progress(f"Verified RomFS integrity: IVFC level {level}/5 (GOOD).")
        ex.require(target.is_file() and target.stat().st_size > 0,
                   "hactool did not produce a RomFS image")


def nca_has_romfs(header):
    for index in range(4):
        start, end = __import__("struct").unpack_from("<II", header, 0x240 + index * 16)
        if not start:
            continue
        fs = header[0x400 + index * 512:0x600 + index * 512]
        if fs[2:5] == bytes((0, 3, 3)):
            return True
    return False


def extract_addon(package, title, index, keys_path, hactool, destination, tickets):
    """Extract one DLC's RomFS into aoc1/ or aoc2/, never into game romfs/."""
    output = destination / f"aoc{index}"
    output.mkdir()
    content = [item for item in title["contents"]
               if item["content_type"] in (4, 5)]
    candidates = []
    for item in content:
        record = package["by_id"].get(item["content_id"])
        if record is None:
            continue
        header = package["headers"][item["content_id"]]
        if record["content_type"] in (4, 5) and nca_has_romfs(header):
            candidates.append((record, header))
    ex.require(bool(candidates),
               f"DLC {title['title_id']} has no Data/PublicData NCA with a RomFS section.")
    with tempfile.TemporaryDirectory(prefix=f"sw-aoc{index}-", dir=destination) as folder:
        work = Path(folder)
        title_keys = work / "title.keys"
        write_title_keys(tickets, title_keys)
        prod_keys = work / "hactool.keys"
        hactool_prod_keys(keys_path, prod_keys)
        environment = dict(os.environ, MNG_TITLE_KEYS=str(title_keys), HOME=str(work))
        for number, (record, _) in enumerate(candidates, 1):
            nca = work / f"{record['name']}"
            copy_nca(package["path"], ex.record_offset(record), record["size"],
                     nca, f"aoc{index}-{number}")
            command = [str(hactool.resolve()), "-x", "-y", "--disablekeywarns",
                       "--suppresskeys", "-k", str(prod_keys),
                       f"--romfsdir={output}", str(nca)]
            code, log = run_hactool(command, environment, f"aoc{index} extract")
            checked = "\n".join(line for line in log.splitlines()
                                 if not UNSIGNED.match(line))
            if code or FAILURE.search(checked):
                raise ValueError(f"hactool failed while extracting DLC aoc{index} "
                                 f"(exit code {code}).")
    marker = output / "System" / "AocVersion.txt"
    ex.require(marker.is_file(),
               f"DLC aoc{index} was extracted but System/AocVersion.txt is missing.")
    version = marker.read_text(encoding="utf-8", errors="replace").strip()
    progress(f"DLC {title['title_id']} extracted separately to aoc{index}/ "
             f"(AocVersion={version or 'unknown'}).")


def materialize(image, output):
    """Stream the merged RomFS into the directory tree expected by the launcher."""
    entries = index_romfs(image)
    ex.require(bool(entries), "Merged RomFS is empty")
    output.mkdir(parents=True)
    last_notice = 0.0
    with image.open("rb") as source:
        for index, entry in enumerate(entries):
            rel = PurePosixPath(entry["path"])
            ex.require(not rel.is_absolute() and rel.parts and
                       all(part not in ("", ".", "..") for part in rel.parts),
                       "Unsafe RomFS path")
            dest = output.joinpath(*rel.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            ex.require(not dest.exists(), "Duplicate RomFS output filename")
            source.seek(entry["offset"])
            remaining = entry["size"]
            with dest.open("xb") as target:
                while remaining:
                    block = source.read(min(8 * 1024 * 1024, remaining))
                    ex.require(bool(block), "Truncated merged RomFS")
                    target.write(block)
                    remaining -= len(block)
                    now = time.monotonic()
                    if now - last_notice >= 0.7:
                        progress(f"RomFS file {index + 1}/{len(entries)}: {rel} "
                                 f"({(entry['size'] - remaining) // (1 << 20)} / "
                                 f"{max(1, entry['size'] // (1 << 20))} MiB)")
                        last_notice = now
            if (index + 1) % 64 == 0 or index + 1 == len(entries):
                progress(f"RomFS file {index + 1}/{len(entries)}: "
                         f"{rel} ({entry['size']:,} bytes)")
            if (index + 1) % 2000 == 0:
                progress(f"Extracted {index + 1}/{len(entries)} RomFS files...")
    progress(f"Extracted {len(entries):,} RomFS files.")


def tree_summary(path):
    count = 0
    total = 0
    for current, dirs, names in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
        for name in names:
            item = Path(current) / name
            ex.require(not item.is_symlink() and item.is_file(),
                       f"Unexpected symlink or non-file in {path}: {item}")
            count += 1
            total += item.stat().st_size
    return count, total


def summarize_game(destination, addons):
    progress("Post-extraction inventory:")
    for folder in ("exefs", "romfs", "aoc1", "aoc2"):
        path = destination / folder
        if not path.is_dir():
            progress(f"  {folder}/: not present")
            continue
        count, total = tree_summary(path)
        progress(f"  {folder}/: {count} files, {total} bytes.")
    checks = (
        ("exefs/main", (destination / "exefs/main").is_file()),
        ("exefs/main.npdm", (destination / "exefs/main.npdm").is_file()),
        ("romfs/System/Version.txt",
         (destination / "romfs/System/Version.txt").is_file()),
    )
    for name, valid in checks:
        progress(f"Essential file {name}: {'OK' if valid else 'MISSING'}.")
    missing = [name for name, valid in checks if not valid]
    ex.require(not missing, "Missing required game files: " + ", ".join(missing))
    for index, title in addons.items():
        marker = destination / f"aoc{index}" / "System" / "AocVersion.txt"
        ex.require(marker.is_file(), f"Missing DLC marker in aoc{index}/")
    progress("Extraction summary: Base and Patch are ready; DLC folders remain "
             "separate from romfs/.")


def import_game(base, update, keys_path, hactool, destination, dlc_paths=()):
    base = Path(base).expanduser().resolve()
    update = Path(update).expanduser().resolve() if update else None
    keys_path = Path(keys_path).expanduser().resolve()
    hactool = Path(hactool).expanduser().resolve()
    destination = Path(destination).expanduser().resolve()
    for path in (base, keys_path):
        ex.require(path.is_file(), f"File not found: {path}")
    if update is not None:
        ex.require(update.is_file(), f"Update file not found: {update}")
        ex.require(base != update, "Base game and Update must be different files")
    dlc_paths = [Path(value).expanduser().resolve() for value in dlc_paths]
    all_inputs = [base, *([update] if update is not None else []), *dlc_paths]
    ex.require(len(set(all_inputs)) == len(all_inputs),
               "Base, Update and DLC package paths must be distinct")
    for path in dlc_paths:
        ex.require(path.is_file(), f"DLC package not found: {path}")
    ex.require(hactool.is_file(), "The bundled hactool executable is missing")
    ex.require(not destination.exists() and not destination.is_symlink(),
               "Destination already exists; choose a new staging directory")
    ex.require(destination.parent.is_dir(), "Destination parent folder is missing")
    keys = ex.load_keys(keys_path)
    ex.require("header_key" in keys, "prod.keys is missing header_key")

    progress("Checking Base and optional Update packages...")
    base_package = inspect_package(base, keys, "Base")
    update_package = inspect_package(update, keys, "external Update") if update else None
    dlc_packages = [
        inspect_package(path, keys, f"DLC {index}")
        for index, path in enumerate(dlc_paths, 1)
    ]
    base_title, patch_title, patch_package, addons = resolve_titles(
        base_package, update_package, dlc_packages)
    base_record, base_header, _ = selected_program(base_package, base_title)
    update_record, update_header, update_content_id = selected_program(
        patch_package, patch_title)
    progress(f"Display version for selected Patch: "
             f"{display_version(patch_package, patch_title, keys)}.")

    tickets = dict(base_package["tickets"])
    packages = [base_package]
    if update_package is not None:
        packages.append(update_package)
    packages.extend(dlc_packages)
    for package in packages:
        for rights, key in package["tickets"].items():
            ex.require(rights not in tickets or tickets[rights] == key,
                       "Conflicting common tickets between selected packages")
            tickets[rights] = key

    addon_size = 0
    for title, package, _source_name in addons.values():
        for item in title["contents"]:
            if item["content_type"] not in (4, 5):
                continue
            record = package["by_id"].get(item["content_id"])
            if record is not None:
                addon_size += record["size"]
    required = base_record["size"] + update_record["size"] + addon_size + 2 * (18 << 30)
    available = shutil.disk_usage(destination.parent).free
    progress(f"Checking temporary disk space: {available // (1 << 30)} GiB free, "
             f"{required // (1 << 30) + 1} GiB required.")
    ex.require(available > required,
               f"Not enough free space: need about {required // (1 << 30) + 1} GiB")

    destination.mkdir(mode=0o700)
    try:
        progress("Extracting and verifying the selected Patch ExeFS...")
        extract_code(patch_package["path"], keys_path,
                     destination / "exefs", update_content_id)
        merged = destination / "merged.romfs"
        merge(base, patch_package["path"], keys_path, hactool, merged,
              (base_record, base_header), (update_record, update_header), tickets)
        progress("Expanding the merged Base + Patch RomFS...")
        materialize(merged, destination / "romfs")
        merged.unlink()
        progress("Removed the temporary merged RomFS image.")

        for index in (1, 2):
            if index in addons:
                title, package, _ = addons[index]
                extract_addon(package, title, index, keys_path, hactool,
                              destination, tickets)
        summarize_game(destination, addons)
        progress("Game files ready for Savage Wind setup.")
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def log_session(args):
    import datetime
    timestamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    progress(f"Import session started: {timestamp}")
    progress(f"Wrapper version: {os.environ.get('SAVAGEWIND_WRAPPER_VERSION', 'portable metadata unavailable')}")
    progress(f"Platform: {platform.system()} {platform.release()} / {platform.machine()}")
    progress(f"Python: {platform.python_version()}")
    selected = [("Base", args.base), ("Update", args.update), ("prod.keys", args.keys)]
    selected.extend((f"DLC package {index}", path)
                    for index, path in enumerate(args.dlc or (), 1))
    for label, path in selected:
        if path is None:
            progress(f"{label}: not selected")
            continue
        readable = path.is_file() and os.access(path, os.R_OK)
        size = path.stat().st_size if path.is_file() else "unknown"
        progress(f"{label}: {path.resolve()} ; exists={path.exists()} ; "
                 f"readable={readable} ; size={size} bytes.")
    progress("prod.keys contents are never printed or included in diagnostics.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="your Base NSP/XCI")
    parser.add_argument("--update", type=Path,
                        help="optional Patch NSP/XCI; omitted when the Base XCI embeds the required Patch")
    parser.add_argument("--dlc", type=Path, action="append", default=[],
                        help="optional BOTW AddOnContent NSP/XCI; may be supplied more than once")
    parser.add_argument("--keys", type=Path, required=True, help="your prod.keys")
    parser.add_argument("--hactool", type=Path, required=True, help="bundled hactool executable")
    parser.add_argument("--dest", type=Path, required=True, help="empty staging directory")
    args = parser.parse_args()
    log_session(args)
    try:
        import_game(args.base, args.update, args.keys, args.hactool, args.dest, args.dlc)
    except Exception as error:
        progress(f"Import failed: {error}")
        traceback.print_exc(file=sys.stdout)
        return 1
    progress("Import completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
