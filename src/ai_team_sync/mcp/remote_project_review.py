"""Read-only project review over the pinned Echo story-bible projection."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Annotated, Literal

import httpx
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import remote_tower as tower


Kind = Literal["outline", "episode", "scene", "beat", "character", "shot", "prompt",
               "h3", "review", "execution", "artifact"]
Role = Literal["stored_source", "compiled_instruction", "executed_instruction",
               "machine_interpretation", "metadata"]
Canon = Literal["canonical", "alternate", "historical", "technical_test", "proposal",
                "superseded", "unclassified"]
FieldState = Literal["available", "missing", "unavailable", "withheld", "deferred", "conflicting"]
ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
NAME_PATTERN = r"^[a-z][a-z0-9_.-]{0,79}$"
HASH_PATTERN = r"^[a-f0-9]{64}$"
CURSOR_PATTERN = r"^[A-Za-z0-9_-]{8,400}$"
RecordID = Annotated[str, Field(pattern=ID_PATTERN)]
FieldName = Annotated[str, Field(pattern=NAME_PATTERN)]
Digest = Annotated[str, Field(pattern=HASH_PATTERN)]
Cursor = Annotated[str, Field(pattern=CURSOR_PATTERN)]
Metadata = Annotated[str, Field(max_length=1024)]
Atom = str | int | float | bool | None
MAX_BATCH = 5
MAX_RESULTS = 20
DEFAULT_RESULTS = 5
MAX_TEXT_PAGE = 8000


class Projection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class ProjectField(Projection):
    name: FieldName
    role: Role
    state: FieldState
    value: Atom | Annotated[list[Atom], Field(max_length=200)] = None
    text_sha256: Digest | None = None
    source: Metadata | None = None


class Association(Projection):
    kind: Kind
    id: RecordID
    relation: FieldName
    position: int | None = None


class Record(Projection):
    kind: Kind
    id: RecordID
    state: Literal["available", "missing", "unavailable", "withheld", "revision_mismatch"]
    label: Metadata | None = None
    canon: Canon | None = None
    material: FieldName | None = None
    revision_sha256: Digest | None = None
    native_revision: RecordID | None = None
    source: Metadata | None = None
    updated_at: Metadata | None = None
    fields: Annotated[list[ProjectField], Field(max_length=200)] = Field(default_factory=list)
    links: Annotated[list[Association], Field(max_length=200)] = Field(default_factory=list)
    links_truncated: bool = False


class Page(Projection):
    version: Literal[1]
    project_id: int
    records: Annotated[list[Record], Field(max_length=MAX_RESULTS)]
    next_cursor: Cursor | None
    related_state: Literal["missing"] | None = None


PROJECT = {"type": "integer", "minimum": 1, "maximum": 2_147_483_647}
KIND = {"type": "string", "enum": list(Kind.__args__)}
ID = {"type": "string", "pattern": ID_PATTERN}
NAME = {"type": "string", "pattern": NAME_PATTERN}
HASH = {"type": "string", "pattern": HASH_PATTERN}

SEARCH = tower._tool(
    "search_project_records",
    "Read-only. Search and page through creative and production records within an exact Tower "
    "project. Filter by recorded canon and material status, or supply related_kind and related_id "
    "to find associations in either direction. Pass next_cursor with the same query for the next "
    "page. Use get_project_record to retrieve the original fields and revisions.",
    {"project_id": PROJECT, "kind": KIND, "q": {"type": "string", "minLength": 1, "maxLength": 160},
     "canon": {"type": "string", "enum": list(Canon.__args__)}, "material": NAME,
     "related_kind": KIND, "related_id": ID,
     "cursor": {"type": "string", "pattern": CURSOR_PATTERN},
     "limit": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS, "default": DEFAULT_RESULTS}},
    ["project_id", "kind"],
)
GET = tower._tool(
    "get_project_record",
    "Read-only. Read up to five exact IDs of one type in a Tower project. Use a single ID to "
    "request a retained revision or a named field. For long source text, continue with the "
    "same ID, field, text_sha256 and next_offset as text_offset. Available text is returned "
    "verbatim. Record and field states explain missing, deferred and withheld data. Source, "
    "compiled, executed and machine interpretation fields retain their recorded roles.",
    {"project_id": PROJECT, "kind": KIND,
     "ids": {"type": "array", "items": ID, "minItems": 1, "maxItems": MAX_BATCH, "uniqueItems": True},
     "revision": ID, "field": NAME, "text_sha256": HASH,
     "text_offset": {"type": "integer", "minimum": 0, "maximum": 2_097_152},
     "text_limit": {"type": "integer", "minimum": 1, "maximum": MAX_TEXT_PAGE}},
    ["project_id", "kind", "ids"],
)
TOOLS = (SEARCH, GET)
ROUTES = {SEARCH.name: "search", GET.name: "record"}

# Typed source fields exclude binary, paths, untyped workflow objects and arbitrary
# nested values. These checks backstop the projection before any string is paged.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ENCODED = re.compile(r"[A-Za-z0-9+/_-]{8,}={0,2}")
_HEX = re.compile(r"[a-fA-F0-9]{12,}")
_HEX_SIGNATURE = re.compile(r"89504e470d0a1a0a|ffd8ff|474946383[79]61|66747970|52494646|4f676753", re.I)
_FRAGMENT = re.compile(r"[A-Za-z0-9+/_=-]{2,128}")
_DIGEST_NAME = re.compile(r"(?:sha256s?|md5|visual_sha)$")
_EVIDENCE_DIGEST_NAMES = frozenset({"keyframe_sha", "script_hash", "content_hash",
                                    "plan_graph_fingerprint", "resolved_fingerprint",
                                    "keyframe_fp", "stage_fp"})
_DIGEST_VALUE = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{64})")
_UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_H3_KEY_FIELDS = frozenset({"predecessor_draft", "sequence_previous_draft",
                            "successors_bound_to_this_revision", "successors_waiting_for_this_draft"})
_ID_NAME = re.compile(r"(?:_ids?|_run|execution_ref|evidence_refs)$")
_EMAIL = re.compile(r"[A-Za-z0-9.!#$%&'+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_MEDIA_URL = re.compile(
    r"(?:\bdata:\s*(?:[a-z][a-z0-9.+-]*/[a-z0-9.+-]+|[,;])|\bfile:"
    r"|https?://[^\s<>\"']+\.(?:png|jpg|jpeg|webp|gif|mp4|webm|wav|mp3)(?:\b|$))",
    re.I,
)
_MEDIA_SIGNATURES = (b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"8BPS", b"\x1aE\xdf\xa3",
                     b"OggS", b"fLaC", b"\xff\xd8\xff", b"ftyp", b"RIFF")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _encoded_media(value: str, *, check_opaque: bool = True) -> bool:
    for match in _HEX.finditer(value):
        token = match.group()
        if len(token) >= 48 or _HEX_SIGNATURE.search(token):
            return True
    for match in _ENCODED.finditer(value):
        token = match.group()
        if len(token) > 512:
            return True
        for shift in range(4):
            decoded = tower._b64_decode(token[shift:])
            if decoded and any(signature in decoded for signature in _MEDIA_SIGNATURES):
                return True
        if check_opaque and len(token) >= 24:
            decoded = tower._b64_decode(token)
            if decoded and tower._binary(decoded) and (
                len(token) >= 64 or sum(ch.isdigit() or ch in "+/=" for ch in token) >= 3
            ):
                return True
    return False


def _unsafe_text(value: str) -> bool:
    decoded = tower._decode_escapes(value)
    # Changes from the existing scrubber are withheld explicitly. The reader
    # never labels transformed text as the original stored wording.
    return (bool(_CONTROL.search(decoded) or _MEDIA_URL.search(decoded) or _EMAIL.search(decoded))
            or tower.scrub(value) != value
            or tower._string_is_media(value)
            or _encoded_media(decoded))


def _digest_value(name: str, value: object) -> bool:
    return (isinstance(value, str) and (name in _EVIDENCE_DIGEST_NAMES or _DIGEST_NAME.search(name) is not None)
            and _DIGEST_VALUE.fullmatch(value) is not None and _HEX_SIGNATURE.match(value) is None)


def _typed_scalar(record_kind: Kind, item: dict, value: str) -> bool:
    name = item["name"]
    return (_digest_value(name, value)
            or item["role"] == "metadata" and (
                _ID_NAME.search(name) is not None and _UUID.fullmatch(value) is not None
                or record_kind == "h3" and name in _H3_KEY_FIELDS
                and re.fullmatch(ID_PATTERN, value) is not None and _safe_identifier(value, "h3")
            ))


def _unsafe_scalar(record_kind: Kind, item: dict, value: str) -> bool:
    return not _typed_scalar(record_kind, item, value) and _unsafe_text(value)


def _joined_media(parts: list[str]) -> bool:
    joined = "".join(parts)
    return bool(_HEX_SIGNATURE.search(joined)) or any(
        decoded and any(signature in decoded for signature in _MEDIA_SIGNATURES)
        for decoded in (tower._b64_decode(joined[shift:]) for shift in range(4))
    )


def _split_media(parts: list[str]) -> bool:
    if len(parts) < 2:
        return False
    if _joined_media(parts):
        return True
    # A benign value can appear between two pieces. Test bounded windows on both
    # sides of a skipped field, so the work does not grow quadratically.
    return any(_joined_media(parts[max(0, i - 6):i] + parts[i + 1:i + 7])
               for i in range(1, len(parts) - 1))


def _unsafe_value(record_kind: Kind, item: dict) -> bool:
    value = item.get("value")
    if isinstance(value, str):
        return _unsafe_scalar(record_kind, item, value)
    if not isinstance(value, list):
        return False
    strings = [v for v in value if isinstance(v, str) and not _typed_scalar(record_kind, item, v)]
    if any(_unsafe_scalar(record_kind, item, v) for v in strings):
        return True
    if _split_media([value for value in strings if _FRAGMENT.fullmatch(value)]):
        return True
    # Check adjacent short fragments as one value before sending any of them.
    run = []
    for piece in [*strings, ""]:
        if _FRAGMENT.fullmatch(piece):
            run.append(piece)
        else:
            if len(run) > 1 and _encoded_media("".join(run)):
                return True
            run.clear()
    return False


def _invalid_source() -> tower.NotConfigured:
    return tower.NotConfigured("INVALID_SOURCE_RESPONSE: Echo did not return a valid project review page.")


def _safe_identifier(identifier: str, kind: Kind | None = None) -> bool:
    tail = identifier.rsplit(":", maxsplit=1)[-1]
    if _UUID.fullmatch(tail) or (_DIGEST_VALUE.fullmatch(tail) and not _HEX_SIGNATURE.match(tail)):
        return not _unsafe_text(identifier.removesuffix(tail))
    if kind == "h3":
        # H3's registered slugs can mix narration, numeric IDs and hex.
        # Still reject an embedded media signature or a scrubbed credential.
        return (tower.scrub(identifier) == identifier
                and not _encoded_media(identifier, check_opaque=False))
    return not _unsafe_text(identifier)


def _checked_cursor(cursor: str | None, records: list[Record]) -> str | None:
    if cursor is None:
        return None
    try:
        query_hash, order, anchor = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if (not isinstance(query_hash, str) or not re.fullmatch(r"[a-f0-9]{16}", query_hash)
                or type(order) is not int or not -(2**63) < order < 2**63
                or not records or anchor != records[-1].id
                or not _safe_identifier(records[-1].id, records[-1].kind)):
            raise ValueError
    except (ValueError, TypeError):
        raise _invalid_source() from None
    canonical = json.dumps([query_hash, order, anchor], separators=(",", ":")).encode("ascii")
    if cursor != base64.urlsafe_b64encode(canonical).decode("ascii").rstrip("="):
        raise _invalid_source()
    return cursor


def _project_page(response: httpx.Response, args: dict, search: bool) -> Page:
    try:
        payload = Page.model_validate_json(response.content)
    except (ValidationError, ValueError):
        raise _invalid_source() from None
    if (
        payload.project_id != args["project_id"]
        or type(payload.version) is not int
        or any(record.kind != args["kind"] for record in payload.records)
        or len({record.id for record in payload.records}) != len(payload.records)
    ):
        raise _invalid_source()
    if search:
        if (len(payload.records) > args.get("limit", DEFAULT_RESULTS)
                or payload.next_cursor is not None and payload.next_cursor == args.get("cursor")
                or payload.related_state is not None and (
                    "related_id" not in args or payload.records or payload.next_cursor is not None)):
            raise _invalid_source()
    elif ([record.id for record in payload.records] != args["ids"]
          or payload.next_cursor is not None or payload.related_state is not None):
        raise _invalid_source()
    for record in payload.records:
        names = [item.name for item in record.fields]
        if record.state == "available":
            if len(set(names)) != len(names):
                raise _invalid_source()
            if args.get("field") is not None and names != [args["field"]]:
                raise _invalid_source()
        elif (record.fields or record.links or record.label is not None):
            raise _invalid_source()
        for item in record.fields:
            if (item.state == "available") != (item.value is not None):
                raise _invalid_source()
            if item.text_sha256 is not None and isinstance(item.value, (str, list)):
                encoded = item.value if isinstance(item.value, str) else _json(item.value)
                if _sha(encoded) != item.text_sha256:
                    raise _invalid_source()
    return payload


def _safe_record(record: Record) -> dict:
    result = record.model_dump(exclude_unset=True)
    withheld = []
    names = (record.material, *(link.relation for link in record.links),
             *(item.name for item in record.fields))
    if (not _safe_identifier(record.id, record.kind)
            or record.native_revision is not None and not _safe_identifier(record.native_revision)
            or any(not _safe_identifier(link.id, link.kind) for link in record.links)
            or any(_encoded_media(s, check_opaque=False) for s in names if s is not None)):
        raise _invalid_source()
    if record.state == "available" and record.revision_sha256 is None:
        result["revision_state"] = "unavailable"
    for name in ("label", "source", "updated_at"):
        value = result.get(name)
        if isinstance(value, str) and _unsafe_text(value):
            del result[name]
            withheld.append(name)
    if withheld:
        result["withheld_metadata"] = withheld
    items = result.get("fields", [])
    fragments = [item["value"] for item in items if isinstance(item.get("value"), str)
                 and not _typed_scalar(record.kind, item, item["value"])
                 and _FRAGMENT.fullmatch(item["value"])]
    fragmented = _split_media(fragments)
    for item in items:
        if item["state"] == "withheld":
            item.pop("text_sha256", None)
        if isinstance(item.get("source"), str) and _unsafe_text(item["source"]):
            item.pop("source")
            item["source_state"] = "withheld"
        if _unsafe_value(record.kind, item) or (
                fragmented and isinstance(item.get("value"), str) and item["value"] in fragments):
            item.pop("value", None)
            item.pop("text_sha256", None)
            item["state"] = "withheld"
            item["reason"] = "external_export_restricted"
    return result


def _page_text(item: dict, args: dict) -> None:
    offset = int(args.get("text_offset", 0))
    expected = args.get("text_sha256")
    value = item.get("value")
    if item["state"] != "available":
        if expected is not None:
            raise tower.BadArgument("TEXT_REVISION_CHANGED: The requested text is unavailable.")
        return
    if not isinstance(value, str):
        if expected is not None and item.get("text_sha256") != expected:
            raise tower.BadArgument("TEXT_REVISION_CHANGED: Retrieve the field again.")
        if offset:
            raise tower.BadArgument("INVALID_OFFSET: This field has a structured value.")
        return
    digest = _sha(value)
    if expected is not None and digest != expected:
        raise tower.BadArgument("TEXT_REVISION_CHANGED: Retrieve the field again from offset zero.")
    if offset > len(value):
        raise tower.BadArgument("INVALID_OFFSET: The text offset exceeds the recorded field length.")
    end = min(len(value), offset + int(args.get("text_limit", MAX_TEXT_PAGE)))
    item["value"] = value[offset:end]
    item["text_sha256"] = digest
    item["text_page"] = {"offset": offset, "total_chars": len(value),
                         "next_offset": end if end < len(value) else None}


def _query(args: dict, search: bool) -> list[tuple[str, str | int]]:
    if search:
        if ("related_kind" in args) != ("related_id" in args):
            raise tower.BadArgument("INVALID_ASSOCIATION: Supply both related_kind and related_id.")
        params = [(key, args[key]) for key in
                  ("kind", "q", "canon", "material", "related_kind", "related_id", "cursor") if key in args]
        return [*params, ("limit", int(args.get("limit", DEFAULT_RESULTS)))]
    if len(args["ids"]) != 1 and ("revision" in args or "field" in args):
        raise tower.BadArgument("INVALID_BATCH: An exact field or revision requires one ID.")
    if "field" not in args and {"text_offset", "text_limit", "text_sha256"} & args.keys():
        raise tower.BadArgument("FIELD_REQUIRED: Text paging requires an exact field.")
    if args.get("text_offset") and "text_sha256" not in args:
        raise tower.BadArgument("HASH_REQUIRED: Text continuation requires the first page's text_sha256.")
    return [("kind", args["kind"]), *(("id", record_id) for record_id in args["ids"]),
            *((key, args[key]) for key in ("revision", "field") if key in args)]


async def call(client: httpx.AsyncClient, name: str, args: dict, echo_url: str,
               output_limit: int) -> list[TextContent]:
    search = name == SEARCH.name
    route = ROUTES[name]
    response = await client.get(f"{echo_url}/api/story-bible/{int(args['project_id'])}/review/{route}",
                                params=_query(args, search))
    if response.status_code in (400, 422):
        raise tower.BadArgument("SOURCE_REQUEST_REJECTED: Echo refused the project review arguments.")
    if response.status_code == 404:
        raise tower.NotConfigured("PROJECT_OR_ROUTE_UNAVAILABLE: Echo returned HTTP 404.")
    if response.status_code == 409:
        raise tower.BadArgument("SOURCE_REVISION_CHANGED: Restart the search or exact read.")
    if response.status_code != 200:
        raise tower.NotConfigured(f"PROJECT_READ_UNAVAILABLE: Echo returned HTTP {response.status_code}.")
    page = _project_page(response, args, search)
    result = {"version": page.version, "project_id": page.project_id,
              "records": [_safe_record(record) for record in page.records],
              "next_cursor": _checked_cursor(page.next_cursor, page.records)}
    if page.related_state is not None:
        result["related_state"] = page.related_state
    if "field" in args:
        items = result["records"][0].get("fields", [])
        if items:
            _page_text(items[0], args)
        elif args.get("text_sha256") is not None:
            raise tower.BadArgument("TEXT_REVISION_CHANGED: The requested record is unavailable.")
    result["returned_sha256"] = _sha(_json(result))
    output = _json(result)
    if len(output) > output_limit:
        raise tower.BadArgument("PAGE_TOO_LARGE: Request fewer records, an exact field, or a smaller text_limit.")
    return [TextContent(type="text", text=output)]
