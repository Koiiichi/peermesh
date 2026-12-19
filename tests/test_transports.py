from __future__ import annotations

import json
import os
import socket
import stat
import struct
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from peermesh import paths
from peermesh.envelope import new_message
from peermesh.registry import Peer, proc_start
from peermesh.transports import codex
from peermesh.transports.claude import CLAUDE_HOLD_NOTE, ClaudeSocketTransport
from peermesh.transports.codex import AppServerSteerer, CodexTransport, _WsRpc

STUB = r"""#!/usr/bin/env python3
import json, os, sys
log = os.environ["STUB_LOG"]
args = sys.argv[1:]
if os.environ.get("STUB_CWD_LOG"):
    with open(os.environ["STUB_CWD_LOG"], "a") as fh:
        fh.write(args[0] + " " + os.getcwd() + "\n")
if args[:1] == ["queue"]:
    with open(log, "a") as fh:
        fh.write(json.dumps({"argv": args}) + "\n")
    sys.exit(int(os.environ.get("STUB_QUEUE_EXIT", "0")))
if args[:2] == ["app-server", "proxy"]:
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method = msg["method"]
        if method == "initialize":
            result = {}
        elif method == "thread/read":
            status = os.environ.get("STUB_TURN_STATUS", "inProgress")
            result = {"thread": {"turns": [{"id": "turn-9", "status": status}]}}
        elif method == "turn/steer":
            with open(log, "a") as fh:
                fh.write(json.dumps({"steer": msg["params"]}) + "\n")
            if os.environ.get("STUB_STEER_HANG"):
                continue
            result = {"turnId": "turn-9"}
        else:
            print(json.dumps({"id": msg["id"], "error": {"message": "unknown"}}), flush=True)
            continue
        print(json.dumps({"method": "noise/notification", "params": {}}), flush=True)
        print(json.dumps({"id": msg["id"], "result": result}), flush=True)
"""


@pytest.fixture
def stub_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "bin").mkdir()
    exe = tmp_path / "bin" / "codex"
    exe.write_text(STUB)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "stub.log"
    monkeypatch.setenv("PEERMESH_CODEX", str(exe))
    monkeypatch.setenv("STUB_LOG", str(log))
    return log


def _codex(**options: Any) -> CodexTransport:
    """A transport for the stub. On a loaded machine the stub can take longer to start and exit
    than the 30 s default, and these tests check the commands, not their speed: the limit only
    stops a hang."""
    return CodexTransport(timeout=600.0, **options)


def _log(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _pair(make_peer: Callable[..., Peer], **target: object) -> tuple[Peer, Peer]:
    a = make_peer(id="claude:a", name="a")
    b = make_peer(id="codex:t-1", name="b", runtime="codex", endpoint="t-1", **target)
    return a, b


def _listen() -> tuple[str, list[bytes], threading.Thread, socket.socket]:
    sock_dir = tempfile.mkdtemp(dir="/tmp")
    path = os.path.join(sock_dir, "s.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    received: list[bytes] = []

    def accept() -> None:
        conn, _ = server.accept()
        with conn:
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            received.append(buf)

    thread = threading.Thread(target=accept)
    thread.start()
    return path, received, thread, server


def _socket_frame(urgency: str, claude_status: str | None) -> dict[str, Any]:
    if claude_status is not None:
        sessions = paths.ensure_private_dir(paths.claude_dir() / "sessions")
        (sessions / f"{os.getpid()}.json").write_text(json.dumps({"status": claude_status}))
    path, received, thread, server = _listen()
    target = Peer(
        id="claude:t",
        name="t",
        runtime="claude",
        pid=os.getpid(),
        proc_start=proc_start(os.getpid()) or "",
        cwd="/",
        git_root=None,
        worktree=None,
        branch=None,
        repo_key=None,
        status="busy",
        last_seen=0.0,
        endpoint=path,
    )
    sender = Peer(**{**target.to_json(), "id": "codex:s", "name": "s", "runtime": "codex"})
    msg = new_message(sender, target, "need review", kind="request", urgency=urgency)
    outcome = ClaudeSocketTransport().deliver(target, "RENDERED", msg)
    thread.join(timeout=5)
    server.close()
    assert outcome.status == "delivered" and outcome.note == CLAUDE_HOLD_NOTE
    frame: dict[str, Any] = json.loads(received[0])
    assert frame["msg_id"] == msg.id
    return frame


def test_claude_socket_frame() -> None:
    frame = _socket_frame("normal", None)
    assert "token" not in json.dumps(frame)
    assert frame == {
        "type": "user",
        "message": {"role": "user", "content": "RENDERED"},
        "priority": "next",
        "msg_id": frame["msg_id"],
    }


@pytest.mark.parametrize("claude_status", ["busy", "waiting", "idle", None])
def test_an_urgent_message_never_gets_the_now_priority(claude_status: str | None) -> None:
    assert _socket_frame("now", claude_status)["priority"] == "next"


def test_claude_socket_missing_is_offline(make_peer: Callable[..., Peer]) -> None:
    a = make_peer(id="codex:a", runtime="codex")
    b = make_peer(id="claude:b", endpoint="/tmp/peermesh-does-not-exist.sock")
    outcome = ClaudeSocketTransport().deliver(b, "x", new_message(a, b, "hi there"))
    assert outcome.status == "refused" and outcome.offline


def test_codex_queue_idle_is_delivered(make_peer: Callable[..., Peer], stub_codex: Path) -> None:
    a, b = _pair(make_peer, status="idle")
    outcome = _codex().deliver(b, "RENDERED", new_message(a, b, "hello"))
    assert outcome.status == "delivered"
    assert _log(stub_codex) == [{"argv": ["queue", "--thread", "t-1", "--message", "RENDERED"]}]


@pytest.fixture
def deleted_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the test in a folder that no longer exists, and record the folder of each codex run."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    log = tmp_path / "cwd.log"
    monkeypatch.setenv("STUB_CWD_LOG", str(log))
    monkeypatch.setenv("HOME", str(tmp_path))
    return log


def test_codex_queue_runs_in_the_folder_of_the_target(
    make_peer: Callable[..., Peer], stub_codex: Path, deleted_cwd: Path, tmp_path: Path
) -> None:
    folder = tmp_path / "project"
    folder.mkdir()
    a, b = _pair(make_peer, status="idle", cwd=str(folder))
    assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "delivered"
    assert deleted_cwd.read_text() == f"queue {os.path.realpath(folder)}\n"


def test_codex_queue_runs_in_home_when_the_target_folder_is_gone(
    make_peer: Callable[..., Peer], stub_codex: Path, deleted_cwd: Path, tmp_path: Path
) -> None:
    a, b = _pair(make_peer, status="idle", cwd=str(tmp_path / "deleted-project"))
    assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "delivered"
    assert deleted_cwd.read_text() == f"queue {os.path.realpath(tmp_path)}\n"


def test_codex_queue_runs_in_root_when_home_is_gone(
    make_peer: Callable[..., Peer],
    stub_codex: Path,
    deleted_cwd: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "no-home"))
    a, b = _pair(make_peer, status="idle", cwd=str(tmp_path / "deleted-project"))
    assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "delivered"
    assert deleted_cwd.read_text() == "queue /\n"


def test_steer_proxy_that_cannot_start_is_not_steered(
    stub_codex: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _daemon_socket()
    monkeypatch.setattr(codex, "_start_folder", lambda preferred=None: str(tmp_path / "missing"))
    assert AppServerSteerer(os.environ["PEERMESH_CODEX"]).steer("t-1", "x") == "not_steered"


def test_steer_proxy_runs_in_home(
    make_peer: Callable[..., Peer], stub_codex: Path, deleted_cwd: Path, tmp_path: Path
) -> None:
    _daemon_socket()
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    assert _codex().deliver(b, "R", msg).status == "delivered"
    assert deleted_cwd.read_text() == f"app-server {os.path.realpath(tmp_path)}\n"


@pytest.mark.parametrize("via", ["PEERMESH_CODEX", "PATH"])
def test_relative_codex_path_still_runs_in_another_folder(
    make_peer: Callable[..., Peer],
    stub_codex: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    via: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    if via == "PATH":
        monkeypatch.delenv("PEERMESH_CODEX")
        # The stub's shebang finds python3 through the rest of PATH.
        monkeypatch.setenv("PATH", "bin" + os.pathsep + os.environ["PATH"])
    else:
        monkeypatch.setenv("PEERMESH_CODEX", "bin/codex")
    folder = tmp_path / "project"
    folder.mkdir()
    a, b = _pair(make_peer, status="idle", cwd=str(folder))
    assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "delivered"
    _daemon_socket()
    a, b = _pair(make_peer, status="busy", cwd=str(folder))
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    assert _codex().deliver(b, "R", msg).status == "delivered"
    assert [next(iter(e)) for e in _log(stub_codex)] == ["argv", "steer"]


def test_codex_queue_busy_is_queued(make_peer: Callable[..., Peer], stub_codex: Path) -> None:
    a, b = _pair(make_peer, status="busy")
    outcome = _codex().deliver(b, "R", new_message(a, b, "hello"))
    assert outcome.status == "queued"


def test_codex_queue_failure_is_refused(
    make_peer: Callable[..., Peer], stub_codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STUB_QUEUE_EXIT", "3")
    a, b = _pair(make_peer, status="idle")
    assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "refused"


def test_codex_missing_binary(
    make_peer: Callable[..., Peer], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _pair(make_peer, status="idle")
    monkeypatch.setenv("PEERMESH_CODEX", "/nonexistent/codex")
    monkeypatch.setenv("PATH", "/nonexistent")
    outcome = _codex().deliver(b, "R", new_message(a, b, "hello"))
    assert outcome.status == "refused" and "codex" in outcome.note


def _daemon_socket() -> None:
    sock = paths.codex_home() / "app-server-control" / "app-server-control.sock"
    sock.parent.mkdir(parents=True)
    sock.touch()


def test_urgent_busy_steers_through_daemon(
    make_peer: Callable[..., Peer], stub_codex: Path
) -> None:
    _daemon_socket()
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop: schema changed", kind="request", urgency="now")
    outcome = _codex().deliver(b, "RENDERED", msg)
    assert outcome.status == "delivered" and "steered" in outcome.note
    assert _log(stub_codex) == [
        {
            "steer": {
                "threadId": "t-1",
                "expectedTurnId": "turn-9",
                "input": [{"type": "text", "text": "RENDERED"}],
            }
        }
    ]


def test_urgent_without_active_turn_falls_back_to_queue(
    make_peer: Callable[..., Peer], stub_codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _daemon_socket()
    monkeypatch.setenv("STUB_TURN_STATUS", "completed")
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    outcome = _codex().deliver(b, "R", msg)
    assert outcome.status == "queued"
    assert [e.get("argv", [None])[0] for e in _log(stub_codex)] == ["queue"]  # type: ignore[index]


def test_steer_without_daemon_is_not_steered(stub_codex: Path) -> None:
    assert AppServerSteerer(os.environ["PEERMESH_CODEX"]).steer("t-1", "x") == "not_steered"


def test_unanswered_steer_is_not_queued_again(
    make_peer: Callable[..., Peer], stub_codex: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _daemon_socket()
    monkeypatch.setenv("STUB_STEER_HANG", "1")
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    transport = _codex(steerer_factory=lambda exe: AppServerSteerer(exe, timeout=1.0))
    outcome = transport.deliver(b, "R", msg)
    assert outcome.status == "refused" and "Do not resend" in outcome.note
    assert [list(e) for e in _log(stub_codex)] == [["steer"]]


def test_steer_write_failure_is_not_steered() -> None:
    from peermesh.transports.codex import _Rpc

    class DeadProc:
        stdout: list[str] = []

        class stdin:  # noqa: N801 - mimics Popen.stdin
            @staticmethod
            def write(text: str) -> None:
                raise BrokenPipeError("proxy exited")

            @staticmethod
            def flush() -> None:
                pass

    steerer = AppServerSteerer("codex", timeout=1.0)
    rpc = _Rpc(DeadProc(), 1.0)  # type: ignore[arg-type]
    rpc.request = lambda method, params: (  # type: ignore[method-assign]
        {"thread": {"turns": [{"id": "t", "status": "inProgress"}]}}
        if method != "turn/steer"
        else _Rpc.request(rpc, method, params)
    )
    rpc.notify = lambda method, params: None  # type: ignore[method-assign]
    assert steerer._steer(rpc, "t-1", "x") == "not_steered"


def test_codex_queue_closed_thread_is_offline(
    make_peer: Callable[..., Peer],
    stub_codex: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail = tmp_path / "bin" / "codex-closed"
    fail.write_text(
        "#!/bin/sh\necho 'Error: thread/queue/add failed: no rollout found for thread id t-1' >&2\n"
        "exit 1\n"
    )
    fail.chmod(0o755)
    monkeypatch.setenv("PEERMESH_CODEX", str(fail))
    a, b = _pair(make_peer, status="idle")
    outcome = _codex().deliver(b, "R", new_message(a, b, "hello"))
    assert outcome.status == "refused" and outcome.offline


class FakeDaemon:
    """A WebSocket app-server on a Unix socket, enough of RFC 6455 for one client."""

    def __init__(
        self,
        codex_home: Path,
        *,
        turn_status: str = "inProgress",
        hang: bool = False,
        ping_forever: bool = False,
    ):
        self.steers: list[dict[str, object]] = []
        self.turn_status, self.hang, self.ping_forever = turn_status, hang, ping_forever
        # A Unix socket address has a short length limit, and pytest paths are long.
        self.dir = tempfile.mkdtemp(dir="/tmp", prefix="pm-ws-")
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(f"{self.dir}/d.sock")
        self.server.listen(1)
        control = codex_home / "app-server-control"
        control.mkdir(parents=True)
        (control / "app-server-control.sock").symlink_to(f"{self.dir}/d.sock")
        threading.Thread(target=self._serve, daemon=True).start()

    def _frame(self, opcode: int, payload: bytes, fin: bool = True) -> bytes:
        size = len(payload)
        length = bytes([size]) if size < 126 else bytes([126]) + struct.pack(">H", size)
        return bytes([(0x80 if fin else 0) | opcode]) + length + payload

    def _serve(self) -> None:
        conn, _ = self.server.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\n\r\n")
        buf = b""

        def read(size: int) -> bytes:
            nonlocal buf
            while len(buf) < size:
                chunk = conn.recv(4096)
                if not chunk:
                    raise EOFError
                buf += chunk
            out, buf = buf[:size], buf[size:]
            return out

        try:
            while True:
                first, second = read(2)
                assert second & 0x80, "a client frame must be masked"
                size = second & 0x7F
                if size == 126:
                    size = struct.unpack(">H", read(2))[0]
                mask = read(4)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(read(size)))
                if first & 0x0F != 0x1:
                    continue
                msg = json.loads(payload)
                if "id" not in msg:
                    continue
                if msg["method"] == "thread/read":
                    result: dict[str, object] = {
                        "thread": {"turns": [{"id": "turn-9", "status": self.turn_status}]}
                    }
                elif msg["method"] == "turn/steer":
                    self.steers.append(msg["params"])
                    while self.ping_forever:
                        conn.sendall(self._frame(0x9, b"ping"))
                        time.sleep(0.01)
                    if self.hang:
                        continue
                    result = {"turnId": "turn-9"}
                else:
                    result = {}
                reply = json.dumps({"id": msg["id"], "result": result}).encode()
                conn.sendall(self._frame(0x9, b"ping"))
                conn.sendall(self._frame(0x1, b'{"method": "noise", "params": {}}'))
                # One message in two frames: a text frame and a continuation frame.
                conn.sendall(self._frame(0x1, reply[:5], fin=False) + self._frame(0x0, reply[5:]))
        except (EOFError, OSError):
            conn.close()


def test_urgent_busy_steers_through_a_websocket_daemon(
    make_peer: Callable[..., Peer], stub_codex: Path
) -> None:
    daemon = FakeDaemon(paths.codex_home())
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop: schema changed", kind="request", urgency="now")
    outcome = _codex().deliver(b, "RENDERED " + "x" * 300, msg)
    assert outcome.status == "delivered" and "steered" in outcome.note
    assert daemon.steers == [
        {
            "threadId": "t-1",
            "expectedTurnId": "turn-9",
            "input": [{"type": "text", "text": "RENDERED " + "x" * 300}],
        }
    ]
    # The proxy of the stub was not used.
    assert _log(stub_codex) == []


def test_websocket_daemon_without_active_turn_falls_back_to_queue(
    make_peer: Callable[..., Peer], stub_codex: Path
) -> None:
    daemon = FakeDaemon(paths.codex_home(), turn_status="completed")
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    assert _codex().deliver(b, "R", msg).status == "queued"
    assert daemon.steers == [] and [list(e) for e in _log(stub_codex)] == [["argv"]]


def test_unanswered_websocket_steer_is_not_queued_again(
    make_peer: Callable[..., Peer], stub_codex: Path
) -> None:
    daemon = FakeDaemon(paths.codex_home(), hang=True)
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    transport = _codex(steerer_factory=lambda exe: AppServerSteerer(exe, timeout=1.0))
    outcome = transport.deliver(b, "R", msg)
    assert outcome.status == "refused" and "Do not resend" in outcome.note
    assert len(daemon.steers) == 1 and _log(stub_codex) == []


def test_pings_do_not_extend_the_wait_for_a_steer_answer(
    make_peer: Callable[..., Peer], stub_codex: Path
) -> None:
    daemon = FakeDaemon(paths.codex_home(), ping_forever=True)
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    transport = _codex(steerer_factory=lambda exe: AppServerSteerer(exe, timeout=0.3))
    started = time.monotonic()
    outcome = transport.deliver(b, "R", msg)
    assert time.monotonic() - started < 2.0
    assert outcome.status == "refused" and "Do not resend" in outcome.note
    assert len(daemon.steers) == 1 and _log(stub_codex) == []


class _SlowPongSocket:
    """A socket whose pong writes are slow. The client reads nothing from it."""

    def settimeout(self, _: float) -> None:
        pass

    def sendall(self, _: bytes) -> None:
        time.sleep(0.02)

    def recv(self, _: int) -> bytes:
        raise AssertionError("every frame is in the buffer")


def test_buffered_pings_do_not_extend_the_wait_for_an_answer() -> None:
    pings = bytes([0x89, 0]) * 200
    answer = b'{"id": 1, "result": {}}'
    rpc = _WsRpc(_SlowPongSocket(), 0.1, pings + bytes([0x81, len(answer)]) + answer)  # type: ignore[arg-type]
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        rpc.request("turn/steer", {})
    assert time.monotonic() - started < 1.0


def test_daemon_that_does_not_upgrade_uses_the_proxy(
    make_peer: Callable[..., Peer], stub_codex: Path
) -> None:
    folder = tempfile.mkdtemp(dir="/tmp", prefix="pm-old-")
    server = socket.socket(socket.AF_UNIX)
    server.bind(f"{folder}/d.sock")
    server.listen(1)

    def refuse() -> None:
        conn, _ = server.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        conn.close()

    threading.Thread(target=refuse, daemon=True).start()
    control = paths.codex_home() / "app-server-control"
    control.mkdir(parents=True)
    (control / "app-server-control.sock").symlink_to(f"{folder}/d.sock")
    a, b = _pair(make_peer, status="busy")
    msg = new_message(a, b, "stop", kind="request", urgency="now")
    outcome = _codex().deliver(b, "R", msg)
    assert outcome.status == "delivered" and [list(e) for e in _log(stub_codex)] == [["steer"]]


def _rollout(path: Path, *events: dict[str, object]) -> str:
    lines = [{"type": "session_meta", "payload": {"id": "t-1"}}]
    lines += [{"type": "event_msg", "payload": event} for event in events]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return str(path)


STARTED = {"type": "task_started", "turn_id": "u-1"}
COMPLETE = {"type": "task_complete", "turn_id": "u-1"}
ABORTED = {"type": "turn_aborted", "turn_id": "u-2", "reason": "interrupted"}


def test_codex_queue_to_an_interrupted_thread_is_queued_with_a_note(
    make_peer: Callable[..., Peer], stub_codex: Path, tmp_path: Path
) -> None:
    rollout = _rollout(tmp_path / "r.jsonl", STARTED, COMPLETE, {"type": "task_started"}, ABORTED)
    a, b = _pair(make_peer, status="idle", transcript=rollout)
    outcome = _codex().deliver(b, "R", new_message(a, b, "hello"))
    assert outcome.status == "queued"
    assert "interrupted" in outcome.note and "terminal" in outcome.note
    # The Claude Code mod shows a note that is not a refusal only when it says this.
    assert "Do not resend" in outcome.note
    assert _log(stub_codex) == [{"argv": ["queue", "--thread", "t-1", "--message", "R"]}]


def test_codex_queue_to_a_busy_interrupted_thread_gets_the_same_note(
    make_peer: Callable[..., Peer], stub_codex: Path, tmp_path: Path
) -> None:
    # An interrupt ends the turn without the Stop hook, so the record can still say busy.
    rollout = _rollout(tmp_path / "r.jsonl", {"type": "task_started"}, ABORTED)
    a, b = _pair(make_peer, status="busy", transcript=rollout)
    outcome = _codex().deliver(b, "R", new_message(a, b, "hello"))
    assert outcome.status == "queued" and "interrupted" in outcome.note


@pytest.mark.parametrize(
    "events",
    [
        (STARTED, COMPLETE),
        (ABORTED, {"type": "task_started"}),
        (ABORTED, {"type": "task_started"}, COMPLETE),
        ({"type": "task_started"}, {"type": "turn_aborted", "reason": "replaced"}),
        (),
    ],
)
def test_codex_queue_to_a_thread_that_was_not_interrupted_is_delivered(
    make_peer: Callable[..., Peer],
    stub_codex: Path,
    tmp_path: Path,
    events: tuple[dict[str, object], ...],
) -> None:
    a, b = _pair(make_peer, status="idle", transcript=_rollout(tmp_path / "r.jsonl", *events))
    assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "delivered"


def test_codex_queue_without_a_readable_rollout_is_delivered(
    make_peer: Callable[..., Peer], stub_codex: Path, tmp_path: Path
) -> None:
    for transcript in (None, str(tmp_path / "missing.jsonl")):
        a, b = _pair(make_peer, status="idle", transcript=transcript)
        assert _codex().deliver(b, "R", new_message(a, b, "hello")).status == "delivered"


def test_the_interrupt_is_found_behind_a_long_tail(tmp_path: Path) -> None:
    rollout = tmp_path / "r.jsonl"
    _rollout(rollout, {"type": "task_started"}, ABORTED)
    with rollout.open("a") as out:
        for _ in range(3000):
            out.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}) + "\n")
    assert codex.interrupted(str(rollout))


def test_a_line_cut_between_two_blocks_is_read_whole(tmp_path: Path) -> None:
    rollout = tmp_path / "r.jsonl"
    _rollout(rollout, {"type": "task_started"}, {**ABORTED, "pad": "x" * 70000})
    assert codex.interrupted(str(rollout))


def test_no_turn_event_in_the_last_8_mib_reads_as_not_interrupted(tmp_path: Path) -> None:
    rollout = tmp_path / "r.jsonl"
    _rollout(rollout, {"type": "task_started"}, ABORTED)
    with rollout.open("a") as out:
        out.write(
            (json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}) + "\n") * 150000
        )
    assert rollout.stat().st_size > 8 * 1024 * 1024
    assert not codex.interrupted(str(rollout))


def test_a_turn_event_type_that_is_not_a_string_is_skipped(tmp_path: Path) -> None:
    rollout = _rollout(tmp_path / "r.jsonl", {"type": "task_started"}, ABORTED, {"type": ["x"]})
    assert codex.interrupted(rollout)


def test_a_rollout_line_nested_past_the_recursion_limit_is_skipped(tmp_path: Path) -> None:
    rollout = tmp_path / "r.jsonl"
    _rollout(rollout, {"type": "task_started"}, ABORTED)
    with rollout.open("a") as out:
        out.write('{"type": "event_msg", "payload": ' + "[" * 100000 + "]" * 100000 + "}\n")
    assert codex.interrupted(str(rollout))
