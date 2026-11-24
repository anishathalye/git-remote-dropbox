import contextlib
import json
import os
import posixpath
import sys
import tempfile
from typing import Any, BinaryIO, Callable, Dict, Optional, Tuple

import dropbox  # type: ignore
import requests

from git_remote_dropbox.constants import CHUNK_SIZE, MAX_RETRIES
from git_remote_dropbox.util import Token, stderr

# https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md
_ERROR_CODE_FATAL = 1
_ERROR_CODE_TRANSFER = 2


class FatalError(Exception):
    """
    Raised for unrecoverable errors that should terminate the transfer agent
    process. Errors specific to a single transfer request are not fatal and
    must not raise this; see TransferAgent._handle_upload/_handle_download.
    """


def _incorrect_offset(api_error: "dropbox.exceptions.ApiError") -> Optional[int]:
    """
    If api_error represents an upload session offset mismatch (raised by
    files_upload_session_start/append_v2/finish when our cursor has fallen
    out of sync with the server, e.g. after a retried request), return the
    offset the server expects. Otherwise return None.
    """
    error = api_error.error
    if isinstance(error, dropbox.files.UploadSessionFinishError):
        if not error.is_lookup_failed():
            return None
        error = error.get_lookup_failed()
    if isinstance(error, dropbox.files.UploadSessionLookupError) and error.is_incorrect_offset():
        offset: int = error.get_incorrect_offset().correct_offset
        return offset
    return None


class TransferAgent:
    """
    A Git LFS "standalone custom transfer agent" that stores LFS objects on
    Dropbox, communicating over stdin/stdout using newline-delimited JSON as
    described at:
    https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md

    Because this is used as a *standalone* transfer agent (configured via
    `lfs.standalonetransferagent`), Git LFS never contacts an API server, and
    the "action" field of transfer requests is always null; the remote
    repository path is derived entirely from the "remote" field of the init
    event.
    """

    def __init__(self, resolve: Callable[[str], Tuple[Token, str]]) -> None:
        """
        Initialize a TransferAgent.

        resolve is called once, with the "remote" field of the init event, and
        must return a connected Token and the repository path to use. It
        should raise FatalError if the remote cannot be resolved.
        """
        self._resolve = resolve
        self._connection: Optional[dropbox.Dropbox] = None
        self._path: str = ""

    def run(self) -> None:
        """
        Run the transfer agent following the custom transfer protocol.
        """
        try:
            self._run()
        except FatalError as e:
            stderr(f"error: {e}\n")
            sys.exit(1)

    def _run(self) -> None:
        init_msg = self._read()
        if init_msg is None:
            return
        if init_msg.get("event") != "init":
            msg_text = f"expected an init event, got {init_msg.get('event')!r}"
            raise FatalError(msg_text)
        try:
            self._handle_init(init_msg)
        except FatalError as e:
            self._send({"error": {"code": _ERROR_CODE_FATAL, "message": str(e)}})
            raise
        self._send({})

        while True:
            msg = self._read()
            if msg is None:
                return
            event = msg.get("event")
            if event == "terminate":
                return
            if event == "upload":
                self._handle_upload(msg)
            elif event == "download":
                self._handle_download(msg)
            else:
                msg_text = f"received unexpected event from git-lfs: {event!r}"
                raise FatalError(msg_text)

    def _handle_init(self, msg: Dict[str, Any]) -> None:
        remote = msg.get("remote")
        if not isinstance(remote, str) or not remote:
            msg_text = "init event is missing the 'remote' field"
            raise FatalError(msg_text)
        token, path = self._resolve(remote)
        self._path = path
        self._connection = token.connect()

    @property
    def _conn(self) -> dropbox.Dropbox:
        if self._connection is None:
            msg = "transfer agent used before it was initialized"
            raise FatalError(msg)
        return self._connection

    def _oid(self, msg: Dict[str, Any]) -> str:
        oid = msg.get("oid")
        if not isinstance(oid, str) or not oid:
            msg_text = f"transfer event is missing a valid 'oid': {msg!r}"
            raise FatalError(msg_text)
        return oid

    def _handle_upload(self, msg: Dict[str, Any]) -> None:
        oid = self._oid(msg)
        try:
            self._upload(oid, msg["path"], msg["size"])
        except FatalError:
            raise
        except Exception as e:  # noqa: BLE001
            self._send({"event": "complete", "oid": oid, "error": {"code": _ERROR_CODE_TRANSFER, "message": str(e)}})
        else:
            self._send({"event": "complete", "oid": oid})

    def _handle_download(self, msg: Dict[str, Any]) -> None:
        oid = self._oid(msg)
        try:
            local_path = self._download(oid, msg["size"])
        except FatalError:
            raise
        except Exception as e:  # noqa: BLE001
            self._send({"event": "complete", "oid": oid, "error": {"code": _ERROR_CODE_TRANSFER, "message": str(e)}})
        else:
            self._send({"event": "complete", "oid": oid, "path": local_path})

    def _object_path(self, oid: str) -> str:
        """
        Return the path to the given LFS object on the remote.

        This mirrors the two-level sharding that Git LFS itself uses for its
        local object cache (oid[0:2]/oid[2:4]/oid).
        """
        return posixpath.join(self._path, "lfs", "objects", oid[0:2], oid[2:4], oid)

    def _remote_object_matches(self, remote_path: str, size: int) -> bool:
        """
        Return whether an object of the given size already exists at
        remote_path on the remote.

        Standalone transfer agents have no API server to ask which objects
        the remote is already missing (unlike the regular push/fetch path),
        so without this check, every push would re-upload every object,
        even ones already present from a previous push.
        """
        try:
            meta = self._conn.files_get_metadata(remote_path)
        except dropbox.exceptions.ApiError as e:
            if not isinstance(e.error, dropbox.files.GetMetadataError):
                raise
            return False
        return isinstance(meta, dropbox.files.FileMetadata) and meta.size == size

    def _upload(self, oid: str, local_path: str, size: int) -> None:
        """
        Upload the LFS object with the given oid to the remote, reading its
        content from local_path.
        """
        actual_size = os.path.getsize(local_path)
        if actual_size != size:
            # a mismatch here would otherwise cause the chunked branch below
            # to spin forever (its loop is driven by the declared size, not
            # by actually reaching the end of the file), or the single-shot
            # branch to silently upload truncated/oversized content
            msg = f"declared size {size} does not match actual size {actual_size} of {local_path}"
            raise ValueError(msg)

        remote_path = self._object_path(oid)
        if self._remote_object_matches(remote_path, size):
            self._progress(oid, size, size)
            return

        mode = dropbox.files.WriteMode.overwrite
        retries = 0

        with open(local_path, "rb") as f:
            if size <= CHUNK_SIZE:
                data = f.read()
                while True:
                    try:
                        self._conn.files_upload(data, remote_path, mode, strict_conflict=True, mute=True)
                    except dropbox.exceptions.InternalServerError:
                        if retries >= MAX_RETRIES:
                            raise
                        retries += 1
                    else:
                        break
                self._progress(oid, size, size)
                return

            cursor = dropbox.files.UploadSessionCursor(offset=0)
            done_uploading = False
            while not done_uploading:
                f.seek(cursor.offset)
                chunk = f.read(CHUNK_SIZE)
                try:
                    if cursor.offset == 0:
                        result = self._conn.files_upload_session_start(chunk)
                        cursor.session_id = result.session_id
                    elif cursor.offset + len(chunk) < size:
                        self._conn.files_upload_session_append_v2(chunk, cursor)
                    else:
                        commit_info = dropbox.files.CommitInfo(remote_path, mode, strict_conflict=True, mute=True)
                        self._conn.files_upload_session_finish(chunk, cursor, commit_info)
                        done_uploading = True
                except dropbox.exceptions.ApiError as api_error:
                    correct_offset = _incorrect_offset(api_error)
                    if correct_offset is None:
                        raise
                    if retries >= MAX_RETRIES:
                        raise
                    retries += 1
                    cursor.offset = correct_offset
                    continue
                except dropbox.exceptions.InternalServerError:
                    if retries >= MAX_RETRIES:
                        raise
                    retries += 1
                    continue
                cursor.offset += len(chunk)
                self._progress(oid, cursor.offset, len(chunk))

    def _download(self, oid: str, size: int) -> str:
        """
        Download the LFS object with the given oid from the remote to a new
        temporary file, and return its path.
        """
        remote_path = self._object_path(oid)
        fd, local_path = tempfile.mkstemp(prefix="git-lfs-dropbox-")
        try:
            with os.fdopen(fd, "wb") as f:
                self._download_to(remote_path, f, oid)
                actual = f.tell()
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(local_path)
            raise
        if actual != size:
            with contextlib.suppress(OSError):
                os.unlink(local_path)
            msg = f"downloaded {actual} bytes, expected {size}"
            raise ValueError(msg)
        return local_path

    def _download_to(self, remote_path: str, f: BinaryIO, oid: str) -> None:
        retries = 0
        while True:
            f.seek(0)
            f.truncate()
            sent = 0
            try:
                _, resp = self._conn.files_download(remote_path)
                with contextlib.closing(resp):
                    for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                        f.write(chunk)
                        sent += len(chunk)
                        self._progress(oid, sent, len(chunk))
            except (dropbox.exceptions.InternalServerError, requests.exceptions.RequestException):
                # InternalServerError can only be raised while establishing
                # the download (the dropbox SDK checks the response status
                # before handing back the streaming body); a dropped
                # connection during the streaming itself surfaces as a
                # requests exception instead, so both need to be retried here
                if retries >= MAX_RETRIES:
                    raise
                retries += 1
            else:
                return

    def _progress(self, oid: str, bytes_so_far: int, bytes_since_last: int) -> None:
        self._send({"event": "progress", "oid": oid, "bytesSoFar": bytes_so_far, "bytesSinceLast": bytes_since_last})

    def _send(self, msg: Dict[str, Any]) -> None:
        """
        Write a single-line JSON message to standard output, per the custom
        transfer protocol. The output must be flushed after every message, or
        git-lfs will hang waiting for a response sitting in an unflushed
        buffer.
        """
        sys.stdout.write(json.dumps(msg))
        sys.stdout.write("\n")
        sys.stdout.flush()

    def _read(self) -> Optional[Dict[str, Any]]:
        """
        Read and parse a single-line JSON message from standard input.

        Return None on EOF (stdin closed without a terminate event).
        """
        while True:
            line = sys.stdin.readline()
            if not line:
                return None
            line = line.strip()
            if line:
                break
        try:
            result: Dict[str, Any] = json.loads(line)
        except json.JSONDecodeError as e:
            msg = f"received invalid JSON from git-lfs: {e}"
            raise FatalError(msg) from e
        return result
