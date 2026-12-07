"""Read the published text artifacts of allowlisted Tower evidence packages."""

import asyncio
import base64
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hashlib
from itertools import count
import json
import os
from pathlib import Path
import re
import stat

from mcp.types import TextContent

from . import remote_tower as tower

ROOT = Path("/opt/tower-evidence")
ALLOWLIST_ENV = "ATS_REMOTE_EVIDENCE_PACKAGES"
DEFAULT_PACKAGE = "rubric-extract-2026-12-06"
MAX_FILE_BYTES = 256 * 1024
MAX_QUERY_BYTES = 64 * 1024
MAX_PAGE_BYTES = 8192  # Even six JSON characters per byte fit the connector output bound.
MAX_INDEX_PAGE = 25
MAX_INDEX_ENTRIES = 512
MAX_PACKAGES = 16
MAX_PATH = 240
MAX_DEPTH = 8
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,119}")
_QUERY_DIR = re.compile(r"(?:[A-Za-z0-9_-]+[_-])?query[-_]results")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BINARY_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

LIST_TOOL = tower._tool(
    "list_evidence_packages", "List allowlisted Tower evidence packages and page through their published file index.",
    {"package": {"type": "string", "maxLength": 80},
     "offset": {"type": "integer", "minimum": 0, "maximum": MAX_INDEX_ENTRIES},
     "limit": tower._lim(MAX_INDEX_PAGE, MAX_INDEX_PAGE)},
)
READ_TOOL = tower._tool(
    "read_evidence_file", "Read one published text artifact. Offsets page through the redacted UTF-8 view. "
    "File size and SHA-256 describe the original bytes.",
    {"package": {"type": "string", "maxLength": 80},
     "path": {"type": "string", "maxLength": MAX_PATH},
     "offset": {"type": "integer", "minimum": 0, "maximum": 2**31 - 1},
     "limit": tower._lim(MAX_PAGE_BYTES, MAX_PAGE_BYTES)}, ["package", "path"],
)
TOOLS = (LIST_TOOL, READ_TOOL)


class _PackageUnavailable(tower.BadArgument):
    pass


def _allowlist() -> tuple[str, ...]:
    names = tuple(dict.fromkeys(name.strip() for name in os.getenv(ALLOWLIST_ENV, DEFAULT_PACKAGE).split(",")
                                if name.strip()))
    if len(names) > MAX_PACKAGES or any(not _PACKAGE.fullmatch(name) or tower.scrub(name) != name for name in names):
        raise tower.NotConfigured("The evidence package allowlist is invalid.")
    return names


def _parts(path: str) -> tuple[str, ...]:
    parts = tuple(path.split("/"))
    if (len(path) > MAX_PATH or len(parts) > MAX_DEPTH
            or any(not _COMPONENT.fullmatch(part) for part in parts) or tower.scrub(path) != path):
        raise tower.BadArgument("EVIDENCE_INVALID_PATH: use a package-relative artifact path.")
    return parts


@contextmanager
def _directory(parts, parent=None):
    # Each opened directory anchors the next lookup. No path component can be
    # redirected through a symlink between validation and the eventual read.
    with ExitStack() as stack:
        for part in parts:
            parent = os.open(part, _DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        yield parent


@contextmanager
def _package(name: str):
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(_directory((*ROOT.parts, name)))
        except OSError:
            raise _PackageUnavailable("EVIDENCE_PACKAGE_UNAVAILABLE: package directory is unavailable.") from None
        yield directory


def _is_private_query_dir(parts: tuple[str, ...]) -> bool:
    return len(parts) == 2 and parts[0] == "_work" and _QUERY_DIR.fullmatch(parts[1]) is not None


def _file_class(parts: tuple[str, ...]) -> str | None:
    folders, name = parts[:-1], parts[-1]
    if "_work" in folders and not _is_private_query_dir(folders):
        return None
    if name == "MANIFEST.json":
        return "manifest"
    if folders and _QUERY_DIR.fullmatch(folders[-1]):
        if name.endswith(".sql"):
            return "query_text"
        if name.endswith(".tsv"):
            return "aggregate_query_result"
    if "_work" not in folders and name.endswith(".md"):
        if "manifest" in name.lower():
            return "manifest"
        return "phase_summary" if name.lower().startswith("phase") else "aggregate_findings"
    return None


def _read_text(directory: int, name: str, cap: int) -> tuple[bytes, str, os.stat_result]:
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("expected a regular file")
        if before.st_size > cap:
            raise tower.BadArgument("EVIDENCE_FILE_TOO_LARGE: artifact exceeds its file-class limit.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(cap + 1)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if len(raw) > cap:
        raise tower.BadArgument("EVIDENCE_FILE_TOO_LARGE: artifact exceeds its file-class limit.")
    if (len(raw), after.st_mtime_ns, after.st_ctime_ns) != (before.st_size, before.st_mtime_ns, before.st_ctime_ns):
        raise tower.BadArgument("EVIDENCE_FILE_CHANGED: artifact changed during the read.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise tower.BadArgument("EVIDENCE_INVALID_TEXT: artifact must be UTF-8 text.") from None
    if _BINARY_CONTROLS.search(text):
        raise tower.BadArgument("EVIDENCE_INVALID_TEXT: artifact must be UTF-8 text.")
    return raw, text, before


def _manifest(directory: int) -> dict:
    try:
        _, text, _ = _read_text(directory, "MANIFEST.json", MAX_QUERY_BYTES)
        rows = json.loads(text)
        if isinstance(rows, list) and all(isinstance(row, dict) and isinstance(row.get("name"), str)
                                          for row in rows):
            by_name = {row["name"]: row for row in rows}
            if len(by_name) == len(rows):
                return by_name
    except (OSError, ValueError, RecursionError):
        pass
    raise tower.BadArgument("EVIDENCE_MANIFEST_INVALID: a readable query manifest with unique entries is required.")


def _query_provenance(directory: int, name: str, sha256: str, file_class: str) -> dict:
    row = _manifest(directory).get(name.rsplit(".", 1)[0], {})
    author = row.get("executed_by")
    hashes = {field: row.get(field) for field in ("query_sha256", "result_sha256")}
    if (row.get("error") or not isinstance(author, str) or not author.strip() or len(author) > 160
            or not all(isinstance(digest, str) and _SHA256.fullmatch(digest) for digest in hashes.values())):
        raise tower.BadArgument("EVIDENCE_MANIFEST_ENTRY_REQUIRED: artifact needs a successful query manifest entry.")
    field = "query_sha256" if file_class == "query_text" else "result_sha256"
    if hashes[field] != sha256:
        raise tower.BadArgument("EVIDENCE_SHA256_MISMATCH: artifact bytes differ from the query manifest.")
    shown_author = _served_text(author)
    if len(json.dumps(shown_author)) > 1024:
        raise tower.BadArgument("EVIDENCE_MANIFEST_INVALID: query executor exceeds the response budget.")
    return {**hashes, "executed_by": shown_author}


def _artifact(directory: int, parts: tuple[str, ...], file_class: str) -> tuple[dict, str, dict]:
    name = parts[-1]
    is_query = file_class in ("query_text", "aggregate_query_result")
    cap = MAX_QUERY_BYTES if is_query or name == "MANIFEST.json" else MAX_FILE_BYTES
    raw, text, info = _read_text(directory, name, cap)
    if name == "MANIFEST.json":
        try:
            if not isinstance(json.loads(text), (dict, list)):
                raise ValueError("expected an object or array")
        except (ValueError, RecursionError):
            raise tower.BadArgument("EVIDENCE_MANIFEST_INVALID: manifest must be a JSON object or array.") from None
    sha256 = hashlib.sha256(raw).hexdigest()
    provenance = _query_provenance(directory, name, sha256, file_class) if is_query else {}
    metadata = {"path": "/".join(parts), "bytes": len(raw), "sha256": sha256,
                "mtime": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(), "file_class": file_class}
    return metadata, text, provenance


def _index(directory: int, prefix: tuple[str, ...], visited) -> list[dict]:
    files = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if next(visited) > MAX_INDEX_ENTRIES:
                raise tower.BadArgument("EVIDENCE_INDEX_TOO_LARGE: package index exceeds its scan budget.")
            parts = (*prefix, entry.name)
            try:
                _parts("/".join(parts))
            except tower.BadArgument:
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if "_work" not in parts or parts == ("_work",) or _is_private_query_dir(parts):
                        with _directory((entry.name,), directory) as child:
                            files.extend(_index(child, parts, visited))
                    continue
                file_class = _file_class(parts)
                if file_class and entry.is_file(follow_symlinks=False):
                    try:
                        metadata, _, provenance = _artifact(directory, parts, file_class)
                    except tower.BadArgument:
                        continue
                    if provenance:
                        metadata["query_provenance"] = provenance
                    files.append(metadata)
            except OSError:
                continue
    return files


def list_packages(arguments: dict) -> dict:
    names = _allowlist()
    name = arguments.get("package")
    if name is not None and name not in names:
        raise tower.BadArgument("EVIDENCE_PACKAGE_NOT_ALLOWED: package is outside the connector allowlist.")
    offset = tower._int(arguments, "offset", lo=0, hi=MAX_INDEX_ENTRIES, default=0)
    limit = tower._int(arguments, "limit", hi=MAX_INDEX_PAGE, default=MAX_INDEX_PAGE)
    packages, total, visited = [], 0, count(1)
    for name in (name,) if name is not None else names:
        try:
            with _package(name) as directory:
                files = sorted(_index(directory, (), visited), key=lambda row: row["path"])
        except (_PackageUnavailable, OSError):
            packages.append({"package": name, "status": "unavailable", "total_bytes": None,
                             "file_count": None, "files": []})
            continue
        start, end = max(0, offset - total), max(0, offset + limit - total)
        packages.append({"package": name, "total_bytes": sum(row["bytes"] for row in files),
                         "file_count": len(files), "files": files[start:end]})
        total += len(files)
    return {"packages": packages, "total_files": total, "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None}


def _served_text(text: str) -> str:
    clean = tower.scrub(text)
    if tower._string_is_media(text) or tower._string_is_media(clean):
        return tower.MEDIA_WITHHELD
    return clean


def read_file(arguments: dict) -> dict:
    name = arguments["package"]
    if name not in _allowlist():
        raise tower.BadArgument("EVIDENCE_PACKAGE_NOT_ALLOWED: package is outside the connector allowlist.")
    parts = _parts(arguments["path"])
    file_class = _file_class(parts)
    if file_class is None:
        raise tower.BadArgument("EVIDENCE_CLASS_REFUSED: artifact class is outside the published scope.")
    offset = tower._int(arguments, "offset", lo=0, default=0)
    limit = tower._int(arguments, "limit", hi=MAX_PAGE_BYTES, default=MAX_PAGE_BYTES)
    with _package(name) as package:
        try:
            with _directory(parts[:-1], package) as parent:
                metadata, text, provenance = _artifact(parent, parts, file_class)
        except OSError:
            raise tower.BadArgument("EVIDENCE_FILE_UNAVAILABLE: artifact is unavailable.") from None

    # Redact the whole document before slicing, so a caller cannot use offsets
    # to cut a secret away from its key or split its recognizable shape.
    served = _served_text(text).encode("utf-8", errors="backslashreplace")
    if offset > len(served):
        raise tower.BadArgument("EVIDENCE_OFFSET_OUT_OF_RANGE: offset exceeds the served byte length.")
    end = min(offset + limit, len(served))
    page = served[offset:end]
    try:
        content, encoding = page.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        # An arbitrary byte range can bisect a Unicode character. Its exact
        # sanitized bytes remain available without inserting replacement text.
        content, encoding = base64.b64encode(page).decode("ascii"), "base64"
    return {"package": name, **metadata, "total_bytes": metadata["bytes"], "served_total_bytes": len(served),
            "byte_range": {"start": offset, "end_exclusive": end}, "encoding": encoding, "text": content,
            "next_offset": end if end < len(served) else None,
            **({"query_provenance": provenance} if provenance else {})}


HANDLERS = {LIST_TOOL.name: list_packages, READ_TOOL.name: read_file}


async def call(name: str, arguments: dict) -> list[TextContent]:
    reply = await asyncio.to_thread(HANDLERS[name], arguments)
    return [TextContent(type="text", text=json.dumps(reply, ensure_ascii=True, separators=(",", ":")))]
