import json
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from queue import Queue
from threading import Thread
from types import SimpleNamespace

import pytest
from conftest import message, write_json

from gtr.files import digest
from gtr.fixtures import _png
from gtr.ipc import MAX_FRAME, MAX_ID, VERSION, Service
from gtr.mock_api import offline_result
from gtr.mtproto import PART_KIB, TelegramAPI


@contextmanager
def service():
    bootstrap = """
import runpy
import socket
import sys

def block_network(event, args):
    if event in {"socket.connect", "socket.bind", "socket.getaddrinfo"}:
        raise AssertionError("network disabled")
    if event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6):
        raise AssertionError("network disabled")

sys.addaudithook(block_network)
runpy.run_module("gtr.ipc", run_name="__main__")
"""
    with subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-c", bootstrap],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as worker:
        packets = Queue()
        sequence = 0

        def reader():
            for line in worker.stdout:
                packets.put(json.loads(line))
            packets.put(None)

        Thread(target=reader, daemon=True).start()

        def begin(method, params=None, version=VERSION):
            nonlocal sequence
            sequence += 1
            worker.stdin.write(json.dumps({
                "v": version, "id": sequence, "method": method, "params": params or {},
            }).encode("ascii") + b"\n")
            worker.stdin.flush()
            return sequence

        def call(method, params=None, version=VERSION):
            request = begin(method, params, version)
            while packet := packets.get(timeout=20):
                assert packet["id"] == request
                if "event" not in packet:
                    return packet.get("result") if "result" in packet else packet["error"]
            raise AssertionError("Service exited unexpectedly")

        try:
            yield worker, begin, call, packets
        finally:
            worker.stdin.close()
            try:
                worker.wait(timeout=4)
            except subprocess.TimeoutExpired:
                worker.kill()


def test_ipc_schema_and_archive_to_verified_package(tmp_path):
    source = write_json(tmp_path / "synthetic", [
        message(1, "Оригинал", photo="image.png"),
        message(2, "Привіт", reply_to_message_id=1,
                forwarded_from="Исторический автор", forwarded_from_hidden=True),
    ])
    (source / "image.png").write_bytes(_png())
    before = digest(source / "image.png")
    with service() as (_, _, call, _):
        assert call("project.list") == {"code": "HANDSHAKE_REQUIRED"}
        assert call("hello", version=900) == {"code": "VERSION_MISMATCH"}
        assert call("hello")["protocol"] == VERSION
        assert call("project.list", {"token": "not a credential"}) == {"code": "INVALID_PARAMS"}
        assert call("unknown") == {"code": "UNKNOWN_METHOD"}
        assert call("update.install", {"path": str(source), "confirmed": False}) == {"code": "INVALID_PARAMS"}
        assert call("project.list") == {"projects": [], "saved_session": False}
        assert call("operation.list") == {"operations": []}
        recorded = call("archive.analyze", {"source": str(source)})
        project = recorded["path"]
        assert recorded["summary"]["messages"] == 2
        assert recorded["summary"]["unique_media_files"] == 1
        assert call("project.open", {"project": project}) == recorded
        params = {"project": project, "chat": 1}
        latest = call("chat.page", {**params, "limit": 1})
        assert latest["before"] == 2
        assert latest["records"][0]["reply"] == 1
        assert latest["records"][0]["forward_privacy"] == "hidden"
        older = call("chat.page", {**params, "before": latest["before"]})
        assert len(older["records"]) == 1 and older["records"][0]["id"] == 1
        assert len(call("chat.page", {**params, "query": "Привіт"})["records"]) == 1
        asset = older["records"][0]["attachment"]
        facts = call("media.inspect", {"project": project, "asset": asset})
        assert facts["image"] and facts["mime"] == "image/png" and "sha256" not in facts
        choices = {**params, "notes": "compact", "language": "uk"}
        assert call("recovery.plan", choices)["summary"]["included"] == 2
        assert call("recovery.prepare", {**choices, "confirmed": False}) == {"code": "INVALID_PARAMS"}
        created = call("recovery.prepare", {**choices, "confirmed": True})
        assert created["summary"]["included"] == 2
        assert call("verify.local", {"project": project, "bundle": created["path"]})["status"] == "verified"
        assert call("storage.info")["originals"] > 0
        assert call("cache.clear", {"confirmed": False}) == {"code": "INVALID_PARAMS"}
        assert call("cancel", {"target": 1}) == {"cancelling": False}
    assert digest(source / "image.png") == before


def test_ipc_rejects_duplicate_keys_and_limits_frames():
    with service() as (worker, _, call, packets):
        assert call("hello")["protocol"] == VERSION
        worker.stdin.write(b'{"v":1,"id":2,"id":3,"method":"project.list","params":{}}\n')
        worker.stdin.flush()
        assert packets.get(timeout=10)["error"]["code"] == "INVALID_REQUEST"
        worker.stdin.write(b" " * (MAX_FRAME + 2))
        worker.stdin.flush()
        assert packets.get(timeout=10)["error"]["code"] == "FRAME_LIMIT"
        assert worker.wait(timeout=10) == 2


@pytest.mark.parametrize(
    ("streamed", "selected"), [(False, False), (True, False), (True, True)],
    ids=["standard", "streamed", "selected-streamed"],
)
@pytest.mark.parametrize(
    "fields",
    [{"text": [4]}, {"text": {"text": "unsupported shape"}}, {"file": 42}, {"date": 42}],
    ids=["wrong-entity", "wrong-text", "wrong-asset", "wrong-date"],
)
def test_ipc_malformed_export_fields_leave_no_project(tmp_path, streamed, selected, fields):
    source = write_json(
        tmp_path / "export", [message(1, **fields)],
        padding="A" * 1024**2 if streamed else "",
    )
    original = source / "result.json"
    checksum = digest(original)
    with service() as (_, _, call, _):
        call("hello")
        assert call("archive.analyze", {"source": str(original if selected else source)}) == {"code": "RECOVERY_ERROR"}
        listing = call("project.list")
        assert listing["projects"] == []
    registry = tmp_path / "local-profile/gAssets/gTR/projects"
    assert not list(registry.iterdir()) and digest(original) == checksum


def test_ipc_exact_message_lookup_does_not_return_a_neighbor(tmp_path):
    source = write_json(tmp_path / "source", [message(1, "First"), message(2, "Highest")])
    with service() as (_, _, call, _):
        call("hello")
        project = call("archive.analyze", {"source": str(source)})["path"]
        with closing(sqlite3.connect(Path(project) / "history.sqlite")) as db, db:
            db.execute("UPDATE messages SET id=? WHERE id=2", (MAX_ID,))
        scope = {"project": project, "chat": 1}
        first = call("chat.page", {**scope, "limit": 1})
        assert first["records"][0]["id"] == MAX_ID and first["before"] == MAX_ID
        exact = call("chat.page", {**scope, "message_id": MAX_ID})
        assert len(exact["records"]) == 1 and exact["records"][0]["text"] == "Highest" and exact["before"] is None
        assert call("chat.page", {**scope, "message_id": 2}) == {"records": [], "before": None}
        assert call("chat.page", {**scope, "chat": 2, "message_id": MAX_ID}) == {"records": [], "before": None}
        assert call("chat.page", {**scope, "message_id": MAX_ID + 1}) == {"code": "INVALID_PARAMS"}
        assert call("chat.page", {**scope, "message_id": 1, "before": MAX_ID}) == {"code": "INVALID_PARAMS"}


def test_large_file_upload_reports_deadline_and_bytes_through_ipc(monkeypatch):
    size = 93_490_660

    async def bounded_upload(awaitable, seconds):
        assert seconds == 833
        return await awaitable

    monkeypatch.setattr("gtr.mtproto.asyncio.wait_for", bounded_upload)

    class FakeUpload:
        async def upload_file(self, path, *, file_name, part_size_kb, progress_callback):
            assert file_name == "synthetic.mp4" and part_size_kb == PART_KIB
            progress_callback(size // 2, size)
            return "uploaded"

    client = TelegramAPI(FakeUpload(), "pm", timed=True)
    output = BytesIO()
    engine = Service(BytesIO(), output)

    def transfer(_, progress):
        progress("upload_item", 48, 218)

        def report(sent, total):
            progress.upload_bytes({"sent": sent, "size": total, "name": "synthetic.mp4"})

        file = SimpleNamespace(stat=lambda: SimpleNamespace(st_size=size))
        assert offline_result(client.upload_file(file, "synthetic.mp4", report, wait=progress.upload_wait)) == "uploaded"
        progress("bind_media", 48, 218)
        return {}

    engine.dispatch(1, transfer, {})
    frames = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [frame.get("stage") for frame in frames] == ["upload_item", "upload_file_parts", "upload_bytes", "bind_media", None]
    assert frames[1]["wait_seconds"] == 833
    assert (frames[2]["done"], frames[2]["total"]) == (size // 2, size)
    assert b"synthetic.mp4" not in output.getvalue()
    assert frames[-1]["result"] == {}


def test_interrupted_worker_keeps_existing_project_and_can_restart(project, tmp_path):
    source = write_json(tmp_path / "other", [message(n, "Архив" * 100) for n in range(1, 6501)])
    original = project / "history.sqlite"
    before = digest(original)
    with service() as (worker, begin, call, packets):
        call("hello")
        target = begin("archive.analyze", {"source": str(source)})
        event = packets.get(timeout=10)
        assert event["id"] == target and event["event"] == "progress"
        worker.kill()
        assert worker.wait(timeout=10) != 0
    assert digest(original) == before
    with service() as (_, _, call, _):
        call("hello")
        assert call("project.list")["projects"] == []
        assert call("project.open", {"project": str(project)})["summary"]["messages"] == 10
        assert call("operation.list")["operations"] == []
    assert (source / "result.json").is_file()
