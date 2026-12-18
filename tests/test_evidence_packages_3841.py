import base64
import hashlib
import json
import os

import pytest

from ai_team_sync.mcp import remote_evidence_packages as evidence
from ai_team_sync.mcp import remote_readonly as rr
from ai_team_sync.mcp.remote_tower import BadArgument
from tests.test_mcp_remote_oauth_3787 import BEARER, REDIRECT, code_for, env, mcp, serve, token

PACKAGE = "rubric-extract-2026-12-06"
QUERIES = "_work/pass2_p1_query_results"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def package(monkeypatch, tmp_path):
    monkeypatch.setattr(evidence, "ROOT", tmp_path)
    monkeypatch.delenv(evidence.ALLOWLIST_ENV, raising=False)
    root = tmp_path / PACKAGE
    root.mkdir()
    return root


def read(path, **args):
    return evidence.read_file({"package": PACKAGE, "path": path, **args})


def make_queries(root, query_path=QUERIES):
    directory = root / query_path
    directory.mkdir(parents=True)
    sql, tsv = b"SELECT count(*) FROM report;\n", b"count\n1\n"
    (directory / "daily.sql").write_bytes(sql)
    (directory / "daily.tsv").write_bytes(tsv)
    row = {"name": "daily", "query_sha256": digest(sql), "result_sha256": digest(tsv),
           "executed_by": "local reporter", "error": None}
    (directory / "MANIFEST.json").write_text(json.dumps([row]))
    return directory, row


def test_index_allowlist_and_pagination(package, monkeypatch):
    (package / "phase1.md").write_text("phase\n")
    (package / "findings.md").write_text("findings\n")
    (package / "MANIFEST.json").write_text("{}")
    other = package.parent / "other"
    other.mkdir()
    (other / "private.md").write_text("private")
    listing = evidence.list_packages({"limit": 1})
    assert listing["next_offset"] == 1
    [entry] = listing["packages"]
    assert entry["package"] == PACKAGE and entry["total_bytes"] == 17
    assert entry["files"] == [{"path": "MANIFEST.json", "bytes": 2,
                               "sha256": digest(b"{}"), "mtime": read("MANIFEST.json")["mtime"],
                               "file_class": "manifest"}]
    page = evidence.list_packages({"offset": 1})
    assert page["next_offset"] is None
    assert [f["file_class"] for f in page["packages"][0]["files"]] == ["aggregate_findings", "phase_summary"]
    with pytest.raises(BadArgument, match="EVIDENCE_PACKAGE_NOT_ALLOWED"):
        evidence.read_file({"package": "other", "path": "private.md"})
    monkeypatch.setenv(evidence.ALLOWLIST_ENV, "other")
    assert [p["package"] for p in evidence.list_packages({})["packages"]] == ["other"]
    monkeypatch.setenv(evidence.ALLOWLIST_ENV, "")
    assert evidence.list_packages({})["packages"] == []


@pytest.mark.parametrize("path", ["/outside.md", "../outside.md", "x/../inside.md", "./inside.md",
                                   "x//inside.md", "x\\inside.md", "bad\x00.md", ".hidden.md"])
def test_path_refusal(package, path):
    with pytest.raises(BadArgument, match="EVIDENCE_INVALID_PATH"):
        read(path)


def test_symlinks_and_nonregular_files(package, monkeypatch):
    outside = package.parent / "outside"
    outside.mkdir()
    (outside / "private.md").write_text("private")
    (package / "linked.md").symlink_to(outside / "private.md")
    (package / "linked-dir").symlink_to(outside, target_is_directory=True)
    os.mkfifo(package / "pipe.md")
    (package / "directory.md").mkdir()
    before = len(os.listdir("/proc/self/fd"))
    for path in ("linked.md", "linked-dir/private.md", "pipe.md", "directory.md"):
        with pytest.raises(BadArgument, match="EVIDENCE_FILE_UNAVAILABLE"):
            read(path)
    assert len(os.listdir("/proc/self/fd")) == before
    assert evidence.list_packages({})["packages"][0]["files"] == []
    alias = package.parent / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv(evidence.ALLOWLIST_ENV, "alias")
    with pytest.raises(BadArgument, match="EVIDENCE_PACKAGE_UNAVAILABLE"):
        evidence.read_file({"package": "alias", "path": "private.md"})
    monkeypatch.delenv(evidence.ALLOWLIST_ENV)
    root_link = package / "root-link"
    root_link.symlink_to(package.parent, target_is_directory=True)
    monkeypatch.setattr(evidence, "ROOT", root_link)
    with pytest.raises(BadArgument, match="EVIDENCE_PACKAGE_UNAVAILABLE"):
        read("phase1.md")


@pytest.mark.parametrize("path", ["units.jsonl", "clip.mp4", "arbitrary.json", "daily.sql",
                                   "_work/catalog/raw.tsv", "_work/catalog/raw.md",
                                   "_work/private.md", f"{QUERIES}/extra.md"])
def test_file_classes_refused(package, path):
    target = package / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("withheld")
    with pytest.raises(BadArgument, match="EVIDENCE_CLASS_REFUSED"):
        read(path)
    assert evidence.list_packages({})["packages"][0]["files"] == []


@pytest.mark.parametrize("query_path", [QUERIES, "_work/pass2_p2_query_results"])
def test_query_manifest_checks_and_provenance(package, query_path):
    query_dir, row = make_queries(package, query_path)
    assert json.loads(read(f"{query_path}/MANIFEST.json")["text"]) == [row]
    listed = evidence.list_packages({})["packages"][0]["files"]
    assert [f["path"] for f in listed] == [f"{query_path}/{name}" for name in (
        "MANIFEST.json", "daily.sql", "daily.tsv",
    )]
    (query_dir / "unlisted.tsv").write_text("count\n1\n")
    for suffix, hash_field in (("sql", "query_sha256"), ("tsv", "result_sha256")):
        page = read(f"{query_path}/daily.{suffix}")
        assert page["sha256"] == row[hash_field]
        assert page["query_provenance"] == {k: row[k] for k in ("query_sha256", "result_sha256", "executed_by")}
        assert page["text"].encode() == (query_dir / f"daily.{suffix}").read_bytes()
    with pytest.raises(BadArgument, match="EVIDENCE_MANIFEST_ENTRY_REQUIRED"):
        read(f"{query_path}/unlisted.tsv")
    (query_dir / "daily.tsv").write_text("tampered\n")
    with pytest.raises(BadArgument, match="EVIDENCE_SHA256_MISMATCH"):
        read(f"{query_path}/daily.tsv")
    listed = evidence.list_packages({})["packages"][0]["files"]
    assert [f["path"] for f in listed] == [f"{query_path}/MANIFEST.json", f"{query_path}/daily.sql"]
    assert listed[1]["query_provenance"]["query_sha256"] == row["query_sha256"]
    (query_dir / "daily.tsv").write_bytes(b"x" * (evidence.MAX_QUERY_BYTES + 1))
    with pytest.raises(BadArgument, match="EVIDENCE_FILE_TOO_LARGE"):
        read(f"{query_path}/daily.tsv")


@pytest.mark.parametrize("query_path", [
    "_work/catalog",
    "_work/pass2_p2_query_results_old",
    "_work/catalog/pass2_p2_query_results",
    "_work/pass2_p2_query_results/nested_query_results",
    "nested/_work/pass2_p2_query_results",
])
def test_private_query_paths_refused_and_unindexed(package, query_path):
    make_queries(package, query_path)
    for name in ("MANIFEST.json", "daily.sql", "daily.tsv"):
        with pytest.raises(BadArgument, match="EVIDENCE_CLASS_REFUSED"):
            read(f"{query_path}/{name}")
    assert evidence.list_packages({})["packages"][0]["files"] == []


def test_paging_whole_file_hash_and_redaction(package):
    raw = ("Aé\n" + "x" * 20 + "\nAuthorization: Bearer synthetic-example-secret\nend\n").encode()
    (package / "phase1.md").write_bytes(raw)
    chunks, offset = [], 0
    while offset is not None:
        page = read("phase1.md", offset=offset, limit=2)
        assert page["sha256"] == digest(raw) and page["total_bytes"] == len(raw)
        assert page["package"] == PACKAGE and page["path"] == "phase1.md" and page["mtime"]
        chunk = (page["text"].encode() if page["encoding"] == "utf-8"
                 else base64.b64decode(page["text"]))
        assert page["byte_range"] == {"start": offset, "end_exclusive": offset + len(chunk)}
        assert len(chunk) <= 2
        chunks.append(chunk)
        offset = page["next_offset"]
    shown = b"".join(chunks)
    assert shown.startswith("Aé\n".encode()) and shown.endswith(b"\nend\n")
    assert b"<redacted>" in shown and b"synthetic" not in shown
    assert page["served_total_bytes"] == len(shown)
    with pytest.raises(BadArgument, match="limit must be an integer"):
        read("phase1.md", limit=evidence.MAX_PAGE_BYTES + 1)
    with pytest.raises(BadArgument, match="EVIDENCE_OFFSET_OUT_OF_RANGE"):
        read("phase1.md", offset=len(shown) + 1)


def publish_index(root, monkeypatch, rows):
    raw = json.dumps({"schema": "tower-evidence-index@1", "files": rows}).encode()
    (root / "EVIDENCE_INDEX.json").write_bytes(raw)
    monkeypatch.setenv(evidence.INDEX_PINS_ENV, f"{PACKAGE}={digest(raw)}")


def test_curated_package_exposes_only_pinned_records_and_receipts(package, monkeypatch):
    receipt = b'{"execution_id":"demo","token":"secret-from-the-original","elapsed_s":2}'
    report = b"Review outcome\n"
    (package / "receipt.json").write_bytes(receipt)
    (package / "report.md").write_bytes(report)
    (package / "unreviewed.md").write_text("not in the publication index")
    publish_index(package, monkeypatch, [
        {"path": "receipt.json", "sha256": digest(receipt), "file_class": "execution_receipt"},
        {"path": "report.md", "sha256": digest(report), "file_class": "report"},
    ])
    listed = evidence.list_packages({"package": PACKAGE, "limit": 1})
    assert listed["next_offset"] == 1
    assert listed["packages"][0]["files"][0]["sha256"] == digest(receipt)
    returned = read("receipt.json")
    assert returned["file_class"] == "execution_receipt" and returned["sha256"] == digest(receipt)
    assert returned["publication_sha256"] == listed["packages"][0]["publication_sha256"]
    assert "secret-from-the-original" not in returned["text"]
    assert "<redacted>" in returned["text"]
    with pytest.raises(BadArgument, match="EVIDENCE_CLASS_REFUSED"):
        read("unreviewed.md")
    (package / "receipt.json").write_text('{"execution_id":"other"}')
    with pytest.raises(BadArgument, match="EVIDENCE_SHA256_MISMATCH"):
        read("receipt.json")
    assert [row["path"] for row in evidence.list_packages({})["packages"][0]["files"]] == ["report.md"]


@pytest.mark.parametrize("name,kind", [("quarantine/data.json", "measurement"), ("_work/raw.json", "measurement"),
                                       ("Quarantine-2026/receipt.json", "execution_receipt"),
                                       ("quarantine2/receipt.json", "execution_receipt"),
                                       ("video.mp4", "report"), ("nested/governed.key", "provenance"),
                                       ("/outside.json", "revision"), ("../outside.json", "revision")])
def test_curated_index_never_enrolls_private_or_binary_paths(package, monkeypatch, name, kind):
    publish_index(package, monkeypatch, [{"path": name, "sha256": "a" * 64, "file_class": kind}])
    with pytest.raises(BadArgument, match="EVIDENCE_PUBLICATION_INVALID"):
        evidence.list_packages({"package": PACKAGE})


def test_publication_mismatch_never_falls_back_to_legacy_discovery(package, monkeypatch):
    (package / "private.md").write_text("private")
    publish_index(package, monkeypatch, [])
    (package / "EVIDENCE_INDEX.json").write_text("{}")
    with pytest.raises(BadArgument, match="EVIDENCE_PUBLICATION_INVALID"):
        read("private.md")
    with pytest.raises(BadArgument, match="EVIDENCE_PUBLICATION_INVALID"):
        evidence.list_packages({"package": PACKAGE})
    assert evidence.list_packages({})["packages"][0]["status"] == "invalid_publication"


def test_curated_publication_refuses_linked_records_and_embedded_media(package, monkeypatch):
    outside = package.parent / "outside.json"
    outside.write_bytes(b'{"note":"outside"}')
    os.link(outside, package / "linked.json")
    encoded_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"123").decode()
    media = json.dumps({"image": "data:image/png;base64," + encoded_png}).encode()
    (package / "media.json").write_bytes(media)
    publish_index(package, monkeypatch, [
        {"path": "linked.json", "sha256": digest(outside.read_bytes()), "file_class": "provenance"},
        {"path": "media.json", "sha256": digest(media), "file_class": "measurement"},
    ])
    with pytest.raises(BadArgument, match="EVIDENCE_FILE_UNAVAILABLE"):
        read("linked.json")
    assert read("media.json")["text"] == "<embedded media withheld>"


def test_curated_receipt_withholds_connection_strings_before_paging(package, monkeypatch):
    raw = (b'{"connection":"postgresql+asyncpg://svc:dummy-PG-password@localhost/x",'
           b'"log":"worker handed back redis://:dummy-redis-password@localhost/0",'
           b'"escaped":"postgresql:\\/\\/svc:dummy-json-password@localhost/y"}')
    (package / "receipt.json").write_bytes(raw)
    publish_index(package, monkeypatch, [{"path": "receipt.json", "sha256": digest(raw), "file_class": "execution_receipt"}])
    reply = read("receipt.json")
    assert reply["text"] == evidence._CONNECTION_WITHHELD
    assert "dummy-" not in reply["text"] and reply["sha256"] == digest(raw)


@pytest.mark.parametrize("url", [
    "postgresql://svc:ab'dummy-password@db/x", 'postgresql://svc:ab"dummy-password@db/x',
    "postgresql://svc:ab<dummy-password@db/x", "postgresql://svc:ab`dummy-password@db/x",
    "clickhouse://svc:dummy-password@db/x", "ldap://svc:dummy-password@db/x",
    "https://svc:dummy-password@example.test/x", "https:%2f%2fsvc:dummy-password%40example.test/x",
    "_postgresql://svc:dummy-password@db/sandbox_", "1https://svc:dummy-password@example.test/x",
    "éhttps://svc:dummy-password@example.test/x", "//svc:dummy-password@example.test/x",
    "https://svc:dummy password@example.test/x", "https://svc:dummy-password＠example.test/x",
    "//svc:dummy\npassword@example.test/x", "Server=local;Uid=svc;Pwd=dummy-password",
    "https:svc:dummy-password@example.test/x", "https:/svc:dummy-password@example.test/x",
    r"https:\\svc:dummy-password@example.test/x", r"https:/\svc:dummy-password@example.test/x",
    "https:⁄⁄svc:dummy-password@example.test/x", "ht\ttps:svc:dummy-password@example.test/x",
    "wss:svc:dummy-password@example.test/x", r"\\svc:dummy-password@example.test/x",
    r"\\tom:dummy-password@example.test/x", r"\\rob:dummy-password@example.test/x",
    r"\\nick:dummy-password@example.test/x",
    r"\/tom:dummy-password@example.test", r"\\/rob:dummy-password@example.test",
    r"see \/nick:dummy-password@example.test", r"\/svc:dummy-password@localhost:5432",
])
@pytest.mark.parametrize("path,kind", [("measurement.json", "measurement"), ("report.md", "report")])
def test_connection_userinfo_never_survives_document_slicing(package, monkeypatch, url, path, kind):
    raw = (json.dumps({"url": url}, ensure_ascii=False) if kind == "measurement" else url).encode()
    (package / path).write_bytes(raw)
    publish_index(package, monkeypatch, [{"path": path, "sha256": digest(raw), "file_class": kind}])
    pages = []
    offset = 0
    while offset is not None:
        reply = read(path, offset=offset, limit=2)
        pages.append(reply["text"])
        offset = reply["next_offset"]
    assert "".join(pages) == evidence._CONNECTION_WITHHELD
    assert reply["sha256"] == digest(raw)


def test_plain_https_link_and_standalone_email_are_readable():
    for value in ("Read https://example.test/info", "Contact owner@example.test"):
        assert evidence._served_text(value) == value


async def test_connector_identity_audit_and_response_bound(env, package):
    (package / "phase1.md").write_text("\t" * evidence.MAX_PAGE_BYTES + "end")
    async with serve(env) as client:
        args = {"name": "read_evidence_file", "arguments": {"package": PACKAGE, "path": "phase1.md"}}
        list_args = {"name": "list_evidence_packages", "arguments": {}}
        unprivileged = await mcp(client, BEARER, "tools/list")
        assert not {args["name"], list_args["name"]} & {t["name"] for t in unprivileged.json()["result"]["tools"]}
        for request in (args, list_args):
            denied = await mcp(client, BEARER, "tools/call", request)
            assert denied.json()["result"]["isError"]
        code, verifier = await code_for(client)
        oauth = (await token(client, grant_type="authorization_code", code=code, code_verifier=verifier,
                             redirect_uri=REDIRECT)).json()
        identity = oauth["access_token"]
        allowed = await mcp(client, identity, "tools/list")
        tools = {t["name"]: t for t in allowed.json()["result"]["tools"]}
        assert all(tools[n]["annotations"]["readOnlyHint"] for n in (args["name"], "list_evidence_packages"))
        returned = (await mcp(client, identity, "tools/call", args)).json()["result"]
        assert not returned["isError"]
        wire_text = returned["content"][0]["text"]
        assert len(wire_text) < rr.MAX_OUTPUT_CHARS
        assert json.loads(wire_text)["next_offset"] == evidence.MAX_PAGE_BYTES
        listed = (await mcp(client, identity, "tools/call", list_args)).json()["result"]
        assert json.loads(listed["content"][0]["text"])["packages"][0]["package"] == PACKAGE
    audit = [json.loads(line) for line in env["audit"].read_text().splitlines()]
    assert any(row.get("tool") == "<unlisted>" and row["outcome"] == "refused" for row in audit)
    for name in (args["name"], "list_evidence_packages"):
        [entry] = [row for row in audit if row.get("tool") == name]
        assert entry["client"] == "oauth:tower-chatgpt" and entry["outcome"] == "ok"
    assert "phase1.md" not in env["audit"].read_text()
