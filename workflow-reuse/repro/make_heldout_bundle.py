"""Build the Step 13 or report archive from the pinned Step 12 ZIP.

This packager uses only the standard library. It does not load credentials,
import the experiment, run a worker, or contact a model. The new manifest lists
every added source/evidence file, excluding the manifest's own bytes.
"""

import argparse
from copy import copy
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
from shutil import copyfileobj
import stat
import struct
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo


PROJECT = Path(__file__).resolve().parents[1]
BASE_SHA256 = "ad12d260ef55ad6f4492b2cced8c3ddd269ed4d79b1ca6d16cdd945ba0272f1a"
BASE_MEMBERS = 802
PREFIX = "workflow-reuse/"
REFERENCE = "runs/heldout-dispatch-reference"
EXCLUDED_EDIT = "runs/edit-transfer-live-attempt-20261119"
EVIDENCE = "repro/heldout-evidence.json"
LOCK = "repro/heldout-lock.json"
MANIFEST = "repro/heldout-bundle-manifest.json"
GUIDE = "REPRODUCE.md"
BASE_MANIFEST = "repro/bundle-manifest.json"
SOURCES = (
    "reproduce_step13.py", "STEP_13_STATUS.md",
    "repro/heldout_trial.py", "repro/heldout_fixtures.py", "repro/schema_gate.py",
    "repro/heldout-plan.json", LOCK, EVIDENCE, "repro/make_heldout_bundle.py",
)
_HEX = re.compile(r"[0-9a-f]{64}\Z")
_SECRET_PATTERNS = (
    re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(rb"-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----"),
    re.compile(rb"(?i)authorization[\"']?\s*[:=]\s*[\"']?bearer\s+[A-Za-z0-9._~+/-]{16,}"),
    re.compile(rb"(?i)[\"'](?:api[_-]?key|access[_-]?token|client[_-]?secret)[\"']\s*:\s*[\"'][A-Za-z0-9_./+-]{16,}[\"']"),
)
_SENSITIVE_NAMES = re.compile(
    r"(?i)(?:^\.env(?:\.|$)|(?:^|[-_.])(?:credentials?|secrets?|api[-_]?keys?|private[-_]?keys?)(?:[-_.]|$))"
)
_RESERVED = re.compile(r"(?i)(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_json(raw):
    def unique_keys(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON object key")
        return result
    return json.loads(raw, object_pairs_hook=unique_keys)


def checked_name(name):
    """Accept one unambiguous portable relative file name, never a directory."""
    require(isinstance(name, str) and bool(name), "invalid archive path")
    path = PurePosixPath(name)
    require(not path.is_absolute() and path.as_posix() == name and not name.endswith("/"),
            f"noncanonical archive path: {name}")
    require(all(part not in {".", ".."} and not part.startswith(".")
                and not part.endswith((".", " ")) and not _RESERVED.match(part)
                and not _SENSITIVE_NAMES.search(part)
                and not any(ord(c) < 32 or c in '\\:<>\"|?*' for c in part)
                for part in path.parts), f"unsafe or sensitive archive path: {name}")
    return path


def scan_content(name, raw):
    require(not any(pattern.search(raw) for pattern in _SECRET_PATTERNS),
            f"sensitive credential pattern in file: {name}")


def read_file(project, name):
    relative = checked_name(name)
    source = project.joinpath(*relative.parts)
    require(source.resolve(strict=True) == source and stat.S_ISREG(source.stat().st_mode)
            and not source.is_symlink(), f"expected an original regular file: {name}")
    raw = source.read_bytes()
    scan_content(name, raw)
    return raw


def reference_files(project, directory_name):
    root = project / directory_name
    require(root.resolve(strict=True) == root and root.is_dir() and not root.is_symlink(),
            f"expected an original evidence directory: {directory_name}")
    present = set()
    for directory, folders, files in os.walk(root, followlinks=False):
        for leaf in folders + files:
            path = Path(directory) / leaf
            name = path.relative_to(project).as_posix()
            checked_name(name)
            require(path.resolve(strict=True) == path and not path.is_symlink(),
                    f"linked evidence path is forbidden: {name}")
            if leaf in files:
                require(stat.S_ISREG(path.stat().st_mode), f"nonregular evidence file: {name}")
                require(path.suffix in {".json", ".txt"}, f"unexpected evidence file type: {name}")
                present.add(name)
    return present


def additions(project=PROJECT, *, include_excluded_edit=False):
    """Read and validate every added byte before creating an output file."""
    project = Path(project).resolve(strict=True)
    result = {name: read_file(project, name) for name in SOURCES}
    index = load_json(result[EVIDENCE])
    require(isinstance(index, dict) and set(index) == {"files", "lock_sha256"},
            "unknown heldout evidence format")
    files = index["files"]
    require(isinstance(files, dict) and REFERENCE + "/summary.json" in files,
            "heldout evidence is missing its reference summary")
    require(isinstance(index["lock_sha256"], str) and _HEX.fullmatch(index["lock_sha256"])
            and index["lock_sha256"] == sha256(result[LOCK]).hexdigest(),
            "heldout evidence lock fingerprint differs")
    require(len({name.casefold() for name in files}) == len(files),
            "case-ambiguous heldout evidence paths")
    for name, expected in files.items():
        path = checked_name(name)
        require(path.parts[:2] == ("runs", "heldout-dispatch-reference")
                and len(path.parts) >= 3 and path.suffix in {".json", ".txt"}
                and isinstance(expected, str) and _HEX.fullmatch(expected),
                f"invalid heldout evidence entry: {name}")
        raw = read_file(project, name)
        require(sha256(raw).hexdigest() == expected, f"heldout evidence fingerprint differs: {name}")
        result[name] = raw
    require(set(files) == reference_files(project, REFERENCE),
            "heldout evidence inventory differs from the complete reference file set")
    if include_excluded_edit:
        excluded = reference_files(project, EXCLUDED_EDIT)
        require(EXCLUDED_EDIT + "/summary.json" in excluded, "missing excluded edit summary")
        result.update({name: read_file(project, name) for name in sorted(excluded)})
    require(len({name.casefold() for name in result}) == len(result),
            "case-ambiguous added files")
    return result


def _compressed_payload(raw, info):
    """Get a member's unchanged local header and compressed data (no extraction)."""
    start = info.header_offset
    header = raw[start:start + 30]
    require(len(header) == 30 and header[:4] == b"PK\x03\x04", "invalid ZIP local header")
    filename_length, extra_length = struct.unpack_from("<HH", header, 26)
    end = start + 30 + filename_length + extra_length + info.compress_size
    require(end <= len(raw), "truncated ZIP member")
    return raw[start:end]


def base_contents(raw):
    require(sha256(raw).hexdigest() == BASE_SHA256, "Step 12 archive SHA-256 differs")
    result = {}
    with ZipFile(BytesIO(raw)) as archive:
        infos = archive.infolist()
        require(len(infos) == BASE_MEMBERS, "Step 12 archive member count differs")
        require(len({info.filename.casefold() for info in infos}) == len(infos),
                "duplicate or case-ambiguous Step 12 archive entries")
        for info in infos:
            name = info.filename
            checked_name(name)
            require(not info.is_dir() and not info.flag_bits & 1
                    and stat.S_IFMT(info.external_attr >> 16) in {0, stat.S_IFREG},
                    f"nonregular or encrypted Step 12 archive member: {name}")
            content = archive.read(info)
            scan_content(name, content)
            result[name] = (info, sha256(content).hexdigest(), _compressed_payload(raw, info))
        require(archive.testzip() is None, "Step 12 archive failed its CRC check")
    return result


def _metadata(info):
    return tuple(getattr(info, field) for field in (
        "filename", "date_time", "compress_type", "comment", "extra", "create_system",
        "create_version", "extract_version", "reserved", "flag_bits", "volume",
        "internal_attr", "external_attr", "header_offset", "CRC", "compress_size", "file_size",
    ))


def add_bytes(archive, name, raw):
    info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    archive.writestr(info, raw, compress_type=ZIP_DEFLATED, compresslevel=6)


def report_documentation(raw):
    guide = read_file(PROJECT, GUIDE)
    guide_name = PREFIX + GUIDE
    manifest_name = PREFIX + BASE_MANIFEST
    with ZipFile(BytesIO(raw)) as archive:
        manifest = load_json(archive.read(manifest_name))
        require(manifest["files"][guide_name] == sha256(archive.read(guide_name)).hexdigest(),
                "original reproduction guide fingerprint differs")
    manifest["files"][guide_name] = sha256(guide).hexdigest()
    manifest_raw = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    scan_content(manifest_name, manifest_raw)
    return {guide_name: guide, manifest_name: manifest_raw}


def build(base, output, *, include_excluded_edit=False):
    base, output = Path(base).resolve(strict=True), Path(output).resolve()
    require(base.is_file() and base.suffix.lower() == ".zip", "choose the original Step 12 ZIP")
    require(output.suffix.lower() == ".zip" and not output.exists(), "choose a fresh .zip output path")
    require(not output.is_relative_to(PROJECT / "runs") and not output.is_relative_to(PROJECT / "repro"),
            "choose an output outside the source and experiment directories")
    raw = base.read_bytes()
    original = base_contents(raw)
    extra = additions(include_excluded_edit=include_excluded_edit)
    replacements = report_documentation(raw) if include_excluded_edit else {}
    names = {PREFIX + name for name in extra}
    manifest_name = PREFIX + MANIFEST
    require(not ({name.casefold() for name in original} &
                 {name.casefold() for name in names | {manifest_name}}),
            "an added file would replace a Step 12 archive member")
    manifest = {"files": {name: sha256(content).hexdigest() for name, content in sorted(extra.items())}}
    manifest_raw = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    scan_content(MANIFEST, manifest_raw)

    # The Step 13 archive preserves the original compressed entries. The report
    # archive rebuilds its directory with a new guide and the matching checksum.
    with BytesIO(raw if not replacements else b"") as buffer:
        if replacements:
            with ZipFile(BytesIO(raw)) as old, ZipFile(buffer, "w") as report:
                for name, (info, _, _) in original.items():
                    content = replacements[name] if name in replacements else old.read(name)
                    report.writestr(copy(info), content)
        with ZipFile(buffer, "a") as archive:
            for name, content in sorted(extra.items()):
                add_bytes(archive, PREFIX + name, content)
            add_bytes(archive, manifest_name, manifest_raw)
        finished_raw = buffer.getvalue()
        with ZipFile(BytesIO(finished_raw)) as archive:
            require(archive.namelist() == [*original, *sorted(names), manifest_name],
                    "completed archive member inventory differs")
            require(archive.testzip() is None, "completed archive failed its CRC check")
            for name, (old_info, old_hash, old_payload) in original.items():
                info = archive.getinfo(name)
                content = archive.read(info)
                if name in replacements:
                    require(content == replacements[name], f"replacement member changed: {name}")
                else:
                    require(sha256(content).hexdigest() == old_hash,
                            f"original Step 12 member changed: {name}")
                if not replacements:
                    require(_metadata(info) == _metadata(old_info)
                            and _compressed_payload(finished_raw, info) == old_payload,
                            f"original Step 12 ZIP entry changed: {name}")
            for name, content in extra.items():
                require(archive.read(PREFIX + name) == content, f"added member changed: {name}")
            require(archive.read(manifest_name) == manifest_raw, "new bundle manifest changed")
        # Verify again before writing: source reads never require a key, and no
        # partially validated destination is created.
        require(sha256(base.read_bytes()).hexdigest() == BASE_SHA256, "base archive changed while packaging")
        buffer.seek(0)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as target:
            try:
                copyfileobj(buffer, target)
                target.flush()
            except OSError:
                target.close()
                output.unlink()
                raise
    return {"members": len(original) + len(extra) + 1, "original_members": len(original),
            "added_files": len(extra), "evidence_files": len(extra) - len(SOURCES),
            "bytes": len(finished_raw), "sha256": sha256(finished_raw).hexdigest(),
            "base_sha256": BASE_SHA256}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True, help="the SHA-256-pinned Step 12 ZIP")
    parser.add_argument("--output", type=Path, required=True, help="a fresh output ZIP path")
    parser.add_argument("--include-excluded-edit", action="store_true",
                        help="add the excluded edit run as separate audit evidence")
    args = parser.parse_args()
    try:
        result = build(args.base, args.output, include_excluded_edit=args.include_excluded_edit)
    except (OSError, ValueError, BadZipFile) as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
