#!/usr/bin/env python

"""
Unit tests for the Git LFS custom transfer agent (git_remote_dropbox.lfs),
exercised against a fake Dropbox connection so they run offline and fast,
unlike the integration tests in test.sh / test-lfs.sh which hit the real
Dropbox API. Run directly with `python tests/test_lfs_agent.py`.
"""

import io
import json
import os
import sys
import tempfile
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import dropbox  # type: ignore

import git_remote_dropbox.lfs as lfs_mod
from git_remote_dropbox.lfs import TransferAgent
from git_remote_dropbox.util import Token


def fake_metadata(size: int) -> "dropbox.files.FileMetadata":
    """
    Construct a dropbox.files.FileMetadata with just `size` set.

    It's a stone-generated class with a required-argument constructor, so we
    bypass __init__ and set the underlying slot directly. This keeps
    isinstance(..., dropbox.files.FileMetadata) checks in production code
    behaving the same as they would against a real SDK response.
    """
    meta = object.__new__(dropbox.files.FileMetadata)
    meta._size_value = size  # noqa: SLF001
    return meta


class FakeSessionResult:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


class FakeResponse:
    def __init__(self, data: bytes, *, fail: bool = False) -> None:
        self._data = data
        self._fail = fail
        self.closed = False

    def iter_content(self, chunk_size: int) -> Any:
        if self._fail:
            raise dropbox.exceptions.InternalServerError("req", 500, "boom mid-stream")  # noqa: EM101
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i : i + chunk_size]

    def close(self) -> None:
        self.closed = True


class FakeConn:
    """
    A fake standing in for dropbox.Dropbox, implementing just the methods the
    transfer agent calls.
    """

    def __init__(self) -> None:
        self.uploaded: Dict[str, bytes] = {}
        self.sessions: Dict[str, bytearray] = {}
        self._next_session = 0
        self.upload_calls = 0

    def files_get_metadata(self, path: str) -> "dropbox.files.FileMetadata":
        if path in self.uploaded:
            return fake_metadata(len(self.uploaded[path]))
        not_found = dropbox.files.GetMetadataError.path(dropbox.files.LookupError.not_found)
        raise dropbox.exceptions.ApiError("req", not_found, "not found", "en")  # noqa: EM101

    def files_upload(
        self,
        data: bytes,
        path: str,
        mode: Any,  # noqa: ARG002
        *,
        strict_conflict: bool = True,  # noqa: ARG002
        mute: bool = True,  # noqa: ARG002
    ) -> None:
        self.upload_calls += 1
        self.uploaded[path] = data

    def files_upload_session_start(self, chunk: bytes) -> FakeSessionResult:
        sid = f"session-{self._next_session}"
        self._next_session += 1
        self.sessions[sid] = bytearray(chunk)
        return FakeSessionResult(sid)

    def files_upload_session_append_v2(self, chunk: bytes, cursor: Any) -> None:
        self.sessions[cursor.session_id].extend(chunk)

    def files_upload_session_finish(self, chunk: bytes, cursor: Any, commit_info: Any) -> None:
        data = self.sessions[cursor.session_id]
        data.extend(chunk)
        self.uploaded[commit_info.path] = bytes(data)

    def files_download(self, path: str) -> Tuple["dropbox.files.FileMetadata", FakeResponse]:
        if path not in self.uploaded:
            raise dropbox.exceptions.ApiError("req", "not_found", "not found", "en")  # noqa: EM101
        data = self.uploaded[path]
        return fake_metadata(len(data)), FakeResponse(data)


class FakeToken:
    def __init__(self, conn: FakeConn) -> None:
        self._conn = conn

    def connect(self) -> FakeConn:
        return self._conn


def remote_path(oid: str) -> str:
    return f"/repo/lfs/objects/{oid[0:2]}/{oid[2:4]}/{oid}"


def set_chunk_size(value: int) -> None:
    # not part of the module's public API, so mypy doesn't consider it
    # explicitly exported; used here to exercise the multi-chunk code paths
    # without needing multi-megabyte test fixtures
    lfs_mod.CHUNK_SIZE = value  # type: ignore[attr-defined]


def make_agent(conn: FakeConn) -> TransferAgent:
    def resolve(remote: str) -> Tuple[Token, str]:  # noqa: ARG001
        return FakeToken(conn), "/repo"  # type: ignore[return-value]

    return TransferAgent(resolve)


def run_agent(agent: TransferAgent, events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    inbound = "\n".join(json.dumps(e) for e in events) + "\n"
    old_in, old_out = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(inbound)
    out = io.StringIO()
    sys.stdout = out
    try:
        agent.run()
    finally:
        sys.stdin, sys.stdout = old_in, old_out
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def with_temp_file(data: bytes) -> str:
    fd, path = tempfile.mkstemp()
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def test_small_upload_single_shot() -> None:
    conn = FakeConn()
    oid = "a" * 64
    path = with_temp_file(b"hello world")
    try:
        msgs = run_agent(
            make_agent(conn),
            [
                {"event": "init", "operation": "upload", "remote": "origin"},
                {"event": "upload", "oid": oid, "size": 11, "path": path, "action": None},
                {"event": "terminate"},
            ],
        )
    finally:
        os.unlink(path)
    assert msgs[0] == {}
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert complete == {"event": "complete", "oid": oid}, complete
    assert conn.uploaded[remote_path(oid)] == b"hello world"
    assert conn.upload_calls == 1


def test_upload_dedup_skips_existing_object() -> None:
    conn = FakeConn()
    oid = "a" * 64
    conn.uploaded[remote_path(oid)] = b"hello world"
    path = with_temp_file(b"hello world")
    try:
        msgs = run_agent(
            make_agent(conn),
            [
                {"event": "init", "operation": "upload", "remote": "origin"},
                {"event": "upload", "oid": oid, "size": 11, "path": path, "action": None},
                {"event": "terminate"},
            ],
        )
    finally:
        os.unlink(path)
    assert conn.upload_calls == 0, "expected upload to be skipped since object already present"
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert complete == {"event": "complete", "oid": oid}
    progress = [m for m in msgs if m.get("event") == "progress"]
    assert progress[-1]["bytesSoFar"] == 11


def test_chunked_upload_with_transient_retry() -> None:
    set_chunk_size(16)
    try:
        calls = {"n": 0}

        class FlakyConn(FakeConn):
            def files_upload_session_append_v2(self, chunk: bytes, cursor: Any) -> None:
                calls["n"] += 1
                if calls["n"] == 1:
                    raise dropbox.exceptions.InternalServerError("req", 500, "boom")  # noqa: EM101
                super().files_upload_session_append_v2(chunk, cursor)

        conn = FlakyConn()
        oid = "b" * 64
        data = bytes(range(50))  # > CHUNK_SIZE -> multiple chunks
        path = with_temp_file(data)
        try:
            msgs = run_agent(
                make_agent(conn),
                [
                    {"event": "init", "operation": "upload", "remote": "origin"},
                    {"event": "upload", "oid": oid, "size": len(data), "path": path, "action": None},
                    {"event": "terminate"},
                ],
            )
        finally:
            os.unlink(path)
        assert conn.uploaded[remote_path(oid)] == data
        complete = next(m for m in msgs if m.get("event") == "complete")
        assert complete == {"event": "complete", "oid": oid}, complete
        progress = [m for m in msgs if m.get("event") == "progress"]
        assert progress[-1]["bytesSoFar"] == len(data)
    finally:
        set_chunk_size(50 * 1024 * 1024)


def test_chunked_upload_retries_on_offset_mismatch() -> None:
    set_chunk_size(16)
    try:
        triggered = {"done": False}

        class OffsetErrorOnceConn(FakeConn):
            def files_upload_session_append_v2(self, chunk: bytes, cursor: Any) -> None:
                if not triggered["done"]:
                    triggered["done"] = True
                    offset_err = dropbox.files.UploadSessionOffsetError(correct_offset=cursor.offset)
                    lookup_err = dropbox.files.UploadSessionLookupError.incorrect_offset(offset_err)
                    raise dropbox.exceptions.ApiError("req", lookup_err, "offset mismatch", "en")  # noqa: EM101
                super().files_upload_session_append_v2(chunk, cursor)

        conn = OffsetErrorOnceConn()
        oid = "1" * 64
        data = bytes(range(50))
        path = with_temp_file(data)
        try:
            msgs = run_agent(
                make_agent(conn),
                [
                    {"event": "init", "operation": "upload", "remote": "origin"},
                    {"event": "upload", "oid": oid, "size": len(data), "path": path, "action": None},
                    {"event": "terminate"},
                ],
            )
        finally:
            os.unlink(path)
        assert conn.uploaded[remote_path(oid)] == data
        complete = next(m for m in msgs if m.get("event") == "complete")
        assert complete == {"event": "complete", "oid": oid}, complete
    finally:
        set_chunk_size(50 * 1024 * 1024)


def test_per_object_upload_failure_does_not_kill_process() -> None:
    oid_fail = "c" * 64
    oid_ok = "d" * 64

    class PoisonedConn(FakeConn):
        def files_upload(
            self, data: bytes, path: str, mode: Any, *, strict_conflict: bool = True, mute: bool = True
        ) -> None:
            if path == remote_path(oid_fail):
                raise dropbox.exceptions.InternalServerError("req", 500, "permanent boom")  # noqa: EM101
            super().files_upload(data, path, mode, strict_conflict=strict_conflict, mute=mute)

    conn = PoisonedConn()
    path_fail = with_temp_file(b"x")
    path_ok = with_temp_file(b"good data")
    try:
        msgs = run_agent(
            make_agent(conn),
            [
                {"event": "init", "operation": "upload", "remote": "origin"},
                {"event": "upload", "oid": oid_fail, "size": 1, "path": path_fail, "action": None},
                {"event": "upload", "oid": oid_ok, "size": 9, "path": path_ok, "action": None},
                {"event": "terminate"},
            ],
        )
    finally:
        os.unlink(path_fail)
        os.unlink(path_ok)
    completes = [m for m in msgs if m.get("event") == "complete"]
    assert completes[0]["oid"] == oid_fail
    assert "error" in completes[0]
    assert completes[1] == {"event": "complete", "oid": oid_ok}, completes[1]


def test_chunked_upload_finish_retries_on_offset_mismatch() -> None:
    # exercises the other branch of _incorrect_offset(): an offset mismatch
    # raised by files_upload_session_finish comes wrapped in an
    # UploadSessionFinishError, which must be unwrapped via
    # get_lookup_failed() before the same incorrect-offset check applies
    set_chunk_size(16)
    try:
        triggered = {"done": False}

        class FinishOffsetErrorOnceConn(FakeConn):
            def files_upload_session_finish(self, chunk: bytes, cursor: Any, commit_info: Any) -> None:
                if not triggered["done"]:
                    triggered["done"] = True
                    offset_err = dropbox.files.UploadSessionOffsetError(correct_offset=cursor.offset)
                    lookup_err = dropbox.files.UploadSessionLookupError.incorrect_offset(offset_err)
                    finish_err = dropbox.files.UploadSessionFinishError.lookup_failed(lookup_err)
                    raise dropbox.exceptions.ApiError("req", finish_err, "offset mismatch", "en")  # noqa: EM101
                super().files_upload_session_finish(chunk, cursor, commit_info)

        conn = FinishOffsetErrorOnceConn()
        oid = "2" * 64
        data = bytes(range(50))
        path = with_temp_file(data)
        try:
            msgs = run_agent(
                make_agent(conn),
                [
                    {"event": "init", "operation": "upload", "remote": "origin"},
                    {"event": "upload", "oid": oid, "size": len(data), "path": path, "action": None},
                    {"event": "terminate"},
                ],
            )
        finally:
            os.unlink(path)
        assert conn.uploaded[remote_path(oid)] == data
        complete = next(m for m in msgs if m.get("event") == "complete")
        assert complete == {"event": "complete", "oid": oid}, complete
    finally:
        set_chunk_size(50 * 1024 * 1024)


def test_upload_size_mismatch_is_per_object_error() -> None:
    oid = "3" * 64
    # declare a size that doesn't match the actual local file contents
    path = with_temp_file(b"short")
    try:
        msgs = run_agent(
            make_agent(FakeConn()),
            [
                {"event": "init", "operation": "upload", "remote": "origin"},
                {"event": "upload", "oid": oid, "size": 999, "path": path, "action": None},
                {"event": "terminate"},
            ],
        )
    finally:
        os.unlink(path)
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert complete["oid"] == oid
    assert "error" in complete


def test_missing_oid_is_fatal_not_a_crash() -> None:
    # a transfer event without "oid" can't be turned into a valid per-object
    # complete reply, so it must be reported the same clean way as other
    # protocol-level failures (FatalError -> stderr message + exit 1),
    # not an unhandled traceback
    conn = FakeConn()
    old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
    sys.stdin = io.StringIO(
        json.dumps({"event": "init", "operation": "upload", "remote": "origin"})
        + "\n"
        + json.dumps({"event": "upload", "size": 1, "path": "/nonexistent", "action": None})
        + "\n"
    )
    sys.stdout = io.StringIO()
    err = io.StringIO()
    sys.stderr = err
    code: Optional[int] = None
    try:
        make_agent(conn).run()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    finally:
        sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
    assert code == 1
    assert "oid" in err.getvalue()


def test_dedup_check_reraises_unexpected_metadata_error() -> None:
    # only a GetMetadataError (the real "object not found" shape) should be
    # treated as "not present, go ahead and upload" -- anything else (e.g. a
    # differently-shaped ApiError) must propagate instead of being silently
    # swallowed as a false "not present"
    class WeirdErrorConn(FakeConn):
        def files_get_metadata(self, path: str) -> "dropbox.files.FileMetadata":  # noqa: ARG002
            raise dropbox.exceptions.ApiError("req", "some_other_error", "unexpected", "en")  # noqa: EM101

    conn = WeirdErrorConn()
    oid = "4" * 64
    path = with_temp_file(b"data")
    try:
        msgs = run_agent(
            make_agent(conn),
            [
                {"event": "init", "operation": "upload", "remote": "origin"},
                {"event": "upload", "oid": oid, "size": 4, "path": path, "action": None},
                {"event": "terminate"},
            ],
        )
    finally:
        os.unlink(path)
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert complete["oid"] == oid
    assert "error" in complete, "expected the unexpected ApiError to surface as a failure, not be swallowed"


def test_download_retries_on_transient_error() -> None:
    class FlakyDownloadConn(FakeConn):
        def __init__(self) -> None:
            super().__init__()
            self.attempts = 0

        def files_download(self, path: str) -> Tuple["dropbox.files.FileMetadata", FakeResponse]:
            self.attempts += 1
            data = self.uploaded[path]
            return fake_metadata(len(data)), FakeResponse(data, fail=self.attempts == 1)

    conn = FlakyDownloadConn()
    oid = "5" * 64
    data = bytes(range(40))
    conn.uploaded[remote_path(oid)] = data
    msgs = run_agent(
        make_agent(conn),
        [
            {"event": "init", "operation": "download", "remote": "origin"},
            {"event": "download", "oid": oid, "size": len(data), "action": None},
            {"event": "terminate"},
        ],
    )
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert "path" in complete, complete
    assert "error" not in complete, complete
    assert conn.attempts == 2
    with open(complete["path"], "rb") as f:
        downloaded = f.read()
    os.unlink(complete["path"])
    assert downloaded == data


def test_chunked_download_matches_source() -> None:
    conn = FakeConn()
    oid = "e" * 64
    data = bytes(range(40))
    conn.uploaded[remote_path(oid)] = data
    msgs = run_agent(
        make_agent(conn),
        [
            {"event": "init", "operation": "download", "remote": "origin"},
            {"event": "download", "oid": oid, "size": len(data), "action": None},
            {"event": "terminate"},
        ],
    )
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert "path" in complete, complete
    assert "error" not in complete, complete
    with open(complete["path"], "rb") as f:
        downloaded = f.read()
    os.unlink(complete["path"])
    assert downloaded == data


def test_download_of_missing_object_is_per_object_error() -> None:
    conn = FakeConn()
    oid = "f" * 64
    msgs = run_agent(
        make_agent(conn),
        [
            {"event": "init", "operation": "download", "remote": "origin"},
            {"event": "download", "oid": oid, "size": 5, "action": None},
            {"event": "terminate"},
        ],
    )
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert complete["oid"] == oid
    assert "error" in complete


def test_download_size_mismatch_is_per_object_error() -> None:
    conn = FakeConn()
    oid = "9" * 64
    conn.uploaded[remote_path(oid)] = b"short"
    msgs = run_agent(
        make_agent(conn),
        [
            {"event": "init", "operation": "download", "remote": "origin"},
            # declare a size that doesn't match what's actually stored
            {"event": "download", "oid": oid, "size": 999, "action": None},
            {"event": "terminate"},
        ],
    )
    complete = next(m for m in msgs if m.get("event") == "complete")
    assert complete["oid"] == oid
    assert "error" in complete


def test_init_failure_reports_structured_error_and_exits() -> None:
    def failing_resolve(remote: str) -> Tuple[Token, str]:  # noqa: ARG001
        msg = "you must log in first with 'git dropbox login'"
        raise lfs_mod.FatalError(msg)

    agent = TransferAgent(failing_resolve)
    old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
    sys.stdin = io.StringIO(json.dumps({"event": "init", "operation": "upload", "remote": "origin"}) + "\n")
    out = io.StringIO()
    sys.stdout = out
    sys.stderr = io.StringIO()
    code: Optional[int] = None
    try:
        agent.run()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    finally:
        sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
    assert code == 1
    reply = json.loads(out.getvalue().strip())
    assert reply == {"error": {"code": 1, "message": "you must log in first with 'git dropbox login'"}}


def test_terminate_without_transfers_is_clean() -> None:
    conn = FakeConn()
    msgs = run_agent(
        make_agent(conn),
        [
            {"event": "init", "operation": "upload", "remote": "origin"},
            {"event": "terminate"},
        ],
    )
    assert msgs == [{}]


TESTS: List[Callable[[], None]] = [
    test_small_upload_single_shot,
    test_upload_dedup_skips_existing_object,
    test_chunked_upload_with_transient_retry,
    test_chunked_upload_retries_on_offset_mismatch,
    test_chunked_upload_finish_retries_on_offset_mismatch,
    test_upload_size_mismatch_is_per_object_error,
    test_missing_oid_is_fatal_not_a_crash,
    test_dedup_check_reraises_unexpected_metadata_error,
    test_per_object_upload_failure_does_not_kill_process,
    test_chunked_download_matches_source,
    test_download_of_missing_object_is_per_object_error,
    test_download_size_mismatch_is_per_object_error,
    test_download_retries_on_transient_error,
    test_init_failure_reports_structured_error_and_exits,
    test_terminate_without_transfers_is_clean,
]


def main() -> None:
    failures = 0
    for test in TESTS:
        try:
            test()
        except AssertionError as e:
            failures += 1
            print(f"FAIL: {test.__name__}: {e}")
        else:
            print(f"ok: {test.__name__}")
    if failures:
        print(f"\n{failures}/{len(TESTS)} tests failed")
        sys.exit(1)
    print(f"\nall {len(TESTS)} tests passed")


if __name__ == "__main__":
    main()
