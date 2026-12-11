#!/usr/bin/env python3
"""Strict parser for Nintendo Switch Content Meta (CNMT) records."""
import hashlib
import struct

META_TYPES = {
    0x80: "Application",
    0x81: "Patch",
    0x82: "AddOnContent",
    0x83: "Delta",
    0x84: "DataPatch",
}

CONTENT_TYPES = {
    0: "Program",
    1: "Meta",
    2: "Control",
    3: "Manual",
    4: "Data",
    5: "PublicData",
    6: "Meta",
    7: "DeltaFragment",
}


def parse_cnmt(data, source="CNMT"):
    """Parse and authenticate a CNMT payload without trusting container filenames."""
    if len(data) < 0x20 + 32:
        raise ValueError(f"{source}: truncated CNMT header or digest")

    expected = data[-32:]
    actual = hashlib.sha256(data[:-32]).digest()
    if actual != expected:
        raise ValueError(f"{source}: CNMT SHA-256 digest mismatch")

    title_id, version, meta_type = struct.unpack_from("<QIB", data, 0)
    ext_size, content_count, meta_count = struct.unpack_from("<HHH", data, 0x0E)
    records_start = 0x20 + ext_size
    records_end = records_start + content_count * 0x38
    metadata_end = records_end + meta_count * 0x10
    if records_start < 0x20 or metadata_end > len(data) - 32:
        raise ValueError(f"{source}: CNMT record table exceeds the authenticated payload")

    kind = META_TYPES.get(meta_type, f"Unknown(0x{meta_type:02X})")
    app_id = title_id
    if meta_type in (0x81, 0x82, 0x83):
        if ext_size < 8:
            raise ValueError(f"{source}: {kind} CNMT has no ApplicationId")
        app_id = struct.unpack_from("<Q", data, 0x20)[0]
    elif meta_type == 0x84:
        if ext_size < 16:
            raise ValueError(f"{source}: {kind} CNMT has no ApplicationId")
        app_id = struct.unpack_from("<Q", data, 0x28)[0]

    contents = []
    for index in range(content_count):
        offset = records_start + index * 0x38
        content_id = data[offset + 0x20:offset + 0x30].hex()
        content_type = data[offset + 0x36]
        contents.append({
            "content_id": content_id,
            "content_type": content_type,
            "content_type_name": CONTENT_TYPES.get(
                content_type, f"Unknown(0x{content_type:02X})"),
            "id_offset": data[offset + 0x37],
        })

    return {
        "title_id": f"{title_id:016X}",
        "version": version,
        "type_id": meta_type,
        "type": kind,
        "application_id": f"{app_id:016X}",
        "extended_header_size": ext_size,
        "content_count": content_count,
        "content_meta_count": meta_count,
        "contents": contents,
        "sha256": actual.hex(),
        "source": source,
    }
