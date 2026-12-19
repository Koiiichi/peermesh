"""The four operations: list, send, reply, status. Transports stay behind one interface."""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar

from peermesh import identity, paths, text
from peermesh.envelope import (
    MAX_HOP,
    EnvelopeError,
    Message,
    is_ack_only,
    new_message,
    render,
    sent_time,
)
from peermesh.errors import PeerError, ProcessCheckError, UnreadableRecord
from peermesh.inbox import Inbox, Waiting
from peermesh.ledger import Ledger
from peermesh.registry import (
    Owner,
    Peer,
    Registry,
    Scope,
    app_keeps,
    claude_native_state,
    claude_session,
    codex_native_state,
    is_alive,
    owner,
    proc_starts,
    scoped,
    started_after,
)
from peermesh.transports import Transport
from peermesh.transports.claude import ClaudeSocketTransport
from peermesh.transports.codex import CodexTransport

T = TypeVar("T")

RATE_LIMIT = 6
RATE_WINDOW_S = 600.0
# A send to a peer that messaged this session within this window continues that thread, so a
# reply sent with peers_send counts toward the hop limit like a reply sent with peers_reply.
CAUSAL_WINDOW_S = 900.0
# A hop counts only when a message answers its parent within this time. Agents in a loop answer
# in seconds; an answer that took longer followed work, so the count starts again.
LOOP_GAP_S = 120.0
# Each line holds the ids of two sessions and the time when the owner reset their loop count.
LOOP_RESETS = "loop-resets.jsonl"
# Shorter than the time that the ledger keeps a recent message in its active file.
RESET_LIFE_S = 900.0
AGENT_ENV = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
THREAD_LIMIT = 8
# Message ids are uuid4 hex. A shorter reference must have MIN_PREFIX characters, so a typo of
# one or two characters cannot match a message by chance.
FULL_ID = 32
MIN_PREFIX = 6
# A reply counts as an acknowledgement only when it left the replying session.
SENT_OUTCOMES = ("delivered", "queued", "pending", "injected")
# Agents routed refused messages through Claude Code's own session messaging, which has no limits.
NO_DETOUR = "Do not send the message through a different channel."
# The kind of state file that a session writes when its peermesh resolves a short message id.
SHORT_IDS = "short-ids"
PENDING_NOTE = "The peer reads the message at its next tool call or prompt."
BRIDGE_NOTE = "The bridge sends the message to the other machine."
BRIDGE_DOWN = (
    "The bridge to {host} is down. The message waits up to 12 hours and goes when the bridge "
    "connects again. Do not wait for an answer in this turn. peers_track shows what became of it."
)
OUTBOX = "outbox"
# A message that the other machine did not take in this time goes stale: it is not sent later.
# Long enough for a night in which the machine that keeps the bridge sleeps.
OUTBOX_TTL_S = 12 * 3600.0
PROMPT_NOTE = (
    "The session waits for its user at a prompt. The message waits, and the session reads it "
    "after the user answers."
)
# Something removed the socket file while Claude Code still listens on it, for example a cleanup
# of the session's temporary folder. Claude Code does not make it again while the session runs.
SOCKET_GONE_NOTE = (
    "The inbox socket of the session does not accept connections, and its process runs. The "
    "message waits, and the session reads it at its next tool call or prompt."
)
PAUSED_NOTE = (
    "The Claude app paused this idle session to free memory. The message waits, and the "
    "session reads it at its next prompt after the app runs it again. peermesh cannot run it; "
    "the user can, by opening the session."
)
# How a ledger outcome reads for a person or an agent that tracks one message.
STATES = {
    "sending": "sending: the delivery did not finish",
    "pending": "pending: waits in the inbox for the next tool call or prompt of the peer",
    "injected": "injected: a hook of the peer put it into the model context",
    "delivered": (
        "accepted: the runtime of the peer took it. It starts a turn or joins the current turn"
    ),
    "queued": "queued: Codex runs it as the next turn of the peer",
    "refused": "refused: not sent",
    "undelivered": "undelivered: the peer session ended before a hook injected it",
}


@dataclass(frozen=True)
class SendResult:
    msg_id: str | None
    to: str
    status: str
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


class Mesh:
    def __init__(
        self,
        registry: Registry,
        ledger: Ledger,
        transports: Mapping[str, Transport],
        clock: Callable[[], float] = time.time,
        inbox: Inbox | None = None,
    ) -> None:
        self.registry = registry
        self.ledger = ledger
        self.transports = transports
        self.clock = clock
        self.inbox = inbox or Inbox()

    @classmethod
    def default(cls) -> Mesh:
        return cls(
            Registry(),
            Ledger(),
            {"claude": ClaudeSocketTransport(), "codex": CodexTransport()},
        )

    def register(self, peer: Peer) -> Peer:
        return self.adopt(peer, self.registry.get(peer.id))

    # Registry invariant. A record names the process that owns its session (pid and ps start
    # time) and its registration (`generation`). adopt, claim and retire are the only writers
    # of records: each re-reads the record under the ledger lock and commits only when the
    # record is still the registration and the owner that the writer saw. A process that
    # cannot tell who it is owns nothing. A SessionEnd ends only a registration stored before
    # the end began (`registered`). Work that runs a subprocess (ps, git, detect) comes before
    # the lock.

    def adopt(
        self,
        peer: Peer,
        seen: Peer | None = None,
        *,
        seen_dead: bool = False,
        resume: bool = False,
    ) -> Peer:
        """Register peer, the session of the calling process, which read its record as `seen`.

        The record gets a new generation. It replaces the stored record when that is gone, or
        when the stored record is still the registration in `seen` and one of these is true:
        peer's process already owns it, peer's process started after its owner's, or that
        owner exited (`seen_dead`) and peer's process is not older than it. A registration
        stored after the read is newer than what the caller saw, so it stays, whatever the
        ages of the processes. Only a SessionStart (`resume`), the runtime's own word that
        peer's process hosts the session now, moves a session from an exited owner to an older
        process, as when a Codex thread opens again in a long-lived app-server. When the stored
        record stays, its live view is returned. Raises UnreadableRecord when the stored record
        exists but cannot be read: that is not absence.
        """
        given = (seen.auto_name or seen.name) if seen else None
        peer.name = given or self.registry.unique_name(peer)
        peer.generation = uuid.uuid4().hex
        with self.ledger.locked():
            current = self.registry.read(peer.id)
            if current is None or (
                seen is not None
                and _same(current, seen)
                and (
                    owner(current) == owner(peer)
                    or started_after(peer.proc_start, current.proc_start)
                    or (
                        seen_dead
                        and (resume or not started_after(current.proc_start, peer.proc_start))
                    )
                )
            ):
                peer.registered = time.time()
                self.registry.put(peer)
        # Outside the lock: the live view, with the user's name, runs ps.
        return self.registry.get(peer.id) or peer

    def claim(
        self, peer_id: str, seen: Peer, caller: Owner | None, change: Callable[[Peer], T]
    ) -> T | None:
        """Run change on the stored record and store it, under the lock, when the record is
        still the registration in `seen` and `caller` owns it. None otherwise, and for an
        unknown caller. change runs under the lock: it sets fields and claims messages only."""
        if caller is None:
            return None
        with self.ledger.locked():
            try:
                current = self.registry.read(peer_id)
            except UnreadableRecord:
                return None
            if current is None or not _same(current, seen) or owner(current) != caller:
                return None
            result = change(current)
            self.registry.put(current)
            return result

    def retire(self, peer_id: str, seen: Peer, *, keep_if_kept: bool = True) -> None:
        """End the registration in `seen`, under the lock: pause it while the Claude app keeps
        its session (and `keep_if_kept`), else remove the record and expire its inbox in the
        same step. A newer registration, of any process, stays as it is."""
        with self.ledger.locked():
            try:
                current = self.registry.read(peer_id)
            except UnreadableRecord:
                return
            if current is None or not _same(current, seen):
                return
            if keep_if_kept and app_keeps(current):
                current.status = "paused"
                self.registry.put(current)
                return
            self.registry.remove(peer_id)
            self.expire_inbox(peer_id, locked=True)

    def prune(self) -> None:
        """Retire the registrations of exited processes, and expire the inboxes that no record
        has. Which processes run is read first, with ps; retire checks each one again. When ps
        gives no trusted answer, no process is known to have exited, so none is retired."""
        records = self.registry.records()
        try:
            starts: dict[int, str] | None = proc_starts([peer.pid for peer in records])
        except ProcessCheckError:
            starts = None
        for peer in records:
            if peer.status == "paused":
                # A paused record ends when the app archives or deletes its session.
                if not app_keeps(peer):
                    self.retire(peer.id, peer, keep_if_kept=False)
            elif starts is not None and not is_alive(peer, starts):
                self.retire(peer.id, peer)
        # A record that cannot be read or parsed stays, with its inbox: it is not a session
        # that ended.
        with self.ledger.locked():
            for peer_id in self.inbox.peer_ids():
                if self.registry.absent(peer_id):
                    self.expire_inbox(peer_id, locked=True)

    def whoami(
        self,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        host_pid: int | None = None,
        *,
        unregistered: str | None = None,
    ) -> Peer:
        """The live session of this process. A session with no live record is registered,
        unless `unregistered` is given: then whoami raises a PeerError with that text."""
        env = os.environ if env is None else env
        runtime, session_id = identity.session_from_env(env)
        existing = self.registry.get(f"{runtime}:{session_id}")
        if existing is not None and existing.status != "paused" and is_alive(existing):
            if existing.pid not in identity.ancestors(identity.visible_pid()):
                raise PeerError(
                    f"The session {existing.name} is not an ancestor of this process. "
                    "Run peers from the shell of your own agent session. " + text.RUN_ALONE
                )
            return existing
        if unregistered is not None:
            raise PeerError(unregistered)
        peer = identity.detect(runtime, session_id, cwd or os.getcwd(), env, host_pid)
        dead = existing is not None and not is_alive(existing)
        adopted = self.adopt(peer, existing, seen_dead=dead)
        if owner(adopted) != owner(peer):
            raise PeerError(text.SUPERSEDED)
        return adopted

    def _enrich(self, peer: Peer) -> Peer:
        """Use the runtime's own status unless a peermesh hook recorded a newer one."""
        if peer.status == "paused" or peer.remote_host:
            # A paused process ended, so its pid can belong to another session now. A remote
            # peer has no pid here: its status comes from the other machine.
            return peer
        if peer.runtime == "claude":
            native = claude_native_state(peer.pid)
        else:
            native = codex_native_state(peer.transcript) if peer.transcript else None
        if native is not None and native[1] >= peer.last_seen:
            peer.status = native[0]
        return peer

    def local_peers(self) -> list[Peer]:
        """Every live peer of this machine, with the status that Claude Code reports when it is
        newer."""
        return [self._enrich(p) for p in self.registry.live()]

    def all_peers(self) -> list[Peer]:
        """Every live peer of this machine, and the peers that each bridge shows."""
        return [*self.local_peers(), *self.registry.remote()]

    def list_peers(self, me: Peer, scope: Scope = "repo") -> list[Peer]:
        peers = [*self.registry.live(), *self.registry.remote()]
        return [self._enrich(p) for p in scoped(peers, me, scope)]

    def send(
        self,
        me: Peer,
        to: str | Sequence[str],
        body: str,
        kind: str = "info",
        urgency: str = "normal",
        *,
        msg_id: str | None = None,
    ) -> list[SendResult]:
        targets = [to] if isinstance(to, str) else list(to)
        if not targets:
            raise PeerError("Name at least one target peer.")
        broadcast = len(targets) > 1
        return [
            self._send_one(
                me,
                t,
                body,
                kind,
                urgency,
                broadcast=broadcast,
                msg_id=None if broadcast else msg_id,
            )
            for t in targets
        ]

    def reply(self, me: Peer, msg_id: str, body: str, *, done: bool = False) -> SendResult:
        """Reply in the thread of msg_id. `done` reports that the requested work is complete."""
        msg_id = self.full_id(msg_id, to=me.id)
        original = self.ledger.find(msg_id)
        if original is None:
            raise PeerError(f"No message with id {msg_id!r} is in the ledger.")
        if original.get("to") != me.id:
            raise PeerError("That message was not sent to this session. Use peers_send.")
        sender_name = str(original.get("from_name", ""))
        sender_id = str(original["from"])
        if is_ack_only(body):
            return self._refused(
                me,
                sender_id,
                sender_name,
                "reply",
                "The reply only acknowledges the message. Do not send it. "
                "Send a reply only when it contains new information, an answer, or a decision.",
            )
        return self._send_one(
            me,
            str(original["from"]),
            body,
            "reply",
            "normal",
            broadcast=False,
            in_reply_to=msg_id,
            thread=str(original.get("thread", msg_id)),
            hop=self._next_hop(original),
            done=done,
            parent=original,
        )

    def status(self, target_ref: str) -> dict[str, Any]:
        target = self.registry.resolve(target_ref)
        if target is None:
            return {"target": target_ref, "alive": False, "note": self._unknown(target_ref, None)}
        self._enrich(target)
        now = self.clock()
        queued = sum(
            1
            for e in self.ledger.latest()
            if e.get("to") == target.id
            and e.get("outcome") == "queued"
            and now - float(e.get("sent_at", 0.0)) < 3600
        )
        pending = len(self.inbox.waiting(target.id))
        return {
            "id": target.id,
            "name": target.name,
            "runtime": target.runtime,
            "status": target.status,
            "alive": target.status != "offline",
            "seconds_since_seen": round(now - target.last_seen),
            "branch": target.branch,
            "worktree": target.worktree,
            "host": target.host,
            "remote_host": target.remote_host,
            "queued_last_hour": queued,
            "pending_in_inbox": pending,
        }

    def _next_hop(self, parent: dict[str, Any]) -> int:
        """The hop of a message that answers parent: one more if it is quick, else zero. The
        owner's reset of the two sessions after parent also gives zero."""
        if self._reset_since(parent):
            return 0
        quick = self.clock() - float(parent.get("sent_at", 0.0)) < LOOP_GAP_S
        return int(parent.get("hop", 0)) + 1 if quick else 0

    def _reset_since(self, parent: dict[str, Any]) -> bool:
        """Whether the owner reset the loop count of parent's two sessions after parent, and no
        message between them passed since: the first message after a reset uses it up."""
        pair = sorted([str(parent.get("from")), str(parent.get("to"))])
        sent = float(parent.get("sent_at", 0.0))
        try:
            lines = self.ledger.path.with_name(LOOP_RESETS).read_text().splitlines()
        except OSError:
            return False
        now = self.clock()
        resets = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("pair") != pair:
                continue
            at = entry.get("at")
            # Strictly later: the first message after the reset is sent in the same second. A
            # reset lasts while the message that used it up stays in the active ledger.
            if isinstance(at, int | float) and sent < at and now - at < RESET_LIFE_S:
                resets.append(float(at))
        if not resets:
            return False
        reset = max(resets)
        # A message with a hop passed the checks, whatever became of it later: an outcome of
        # undelivered must not give the reset back. A refusal record has no hop.
        return not any(
            sorted([str(e.get("from")), str(e.get("to"))]) == pair
            and "hop" in e
            and float(e.get("sent_at", 0.0)) >= reset
            for e in self.ledger.latest()
        )

    def reset_loop(self, first: str, second: str, env: Mapping[str, str]) -> str:
        """Start the loop count between two sessions again at their next message. Refuses in an
        agent session, as a guard against a mistake: a process of this user can still write the
        file."""
        if any(env.get(name) for name in AGENT_ENV):
            raise PeerError("Only the owner resets the loop count, from a terminal. Ask the user.")
        peers = []
        for ref in (first, second):
            peer = self.registry.resolve(ref)
            if peer is None:
                raise PeerError(f"No live peer has the name or id {ref!r}.")
            peers.append(peer)
        if peers[0].id == peers[1].id:
            raise PeerError("Name two different sessions.")
        entry = {"pair": sorted(p.id for p in peers), "at": self.clock()}
        with self.ledger.locked():
            paths.ensure_private_dir(self.ledger.path.parent)
            with self.ledger.path.with_name(LOOP_RESETS).open("a") as fh:
                fh.write(json.dumps(entry) + "\n")
        note = (
            f"The loop count between {peers[0].name} and {peers[1].name} starts again at their "
            "next message."
        )
        # The other machine checks its own sends before they cross, and learns of this reset
        # only from a message that crosses from here.
        local = [p for p in peers if not p.remote_host]
        remote = [p for p in peers if p.remote_host]
        if remote and local:
            note += (
                f" This covers a message from {local[0].name}. For a message from"
                f" {remote[0].name}, run this command on {remote[0].remote_host} too."
            )
        elif remote:
            note += f" Both sessions are on {remote[0].remote_host}: run this command there."
        return note

    def _loop_refusal(self, parent: dict[str, Any]) -> str:
        ends = float(parent.get("sent_at", 0.0)) + LOOP_GAP_S
        wait = max(1, int(ends - self.clock()) + 1)
        at = time.strftime("%H:%M:%S %Z", time.localtime(ends))
        return (
            f"loop limit: {MAX_HOP} messages in this thread answered each other in quick "
            f"sequence. The limit ends at {at}, in {wait} seconds. This is 2 minutes after the "
            "last message from the peer. Send the message after that time. To continue before "
            "that time, ask the user to run `peers loop reset <your name> <peer name>` in a "
            "terminal. Do not send the message through a different channel."
        )

    def full_id(self, ref: str, *, to: str | None = None) -> str:
        """The message id that ref names. Frames show ids shortened to SHORT_ID characters.

        A prefix that matches no message comes back unchanged, so the caller reports the id as
        not found.
        """
        if not MIN_PREFIX <= len(ref) < FULL_ID:
            return ref
        matches = {
            str(e["id"]) for e in self.ledger.with_prefix(ref) if to is None or e.get("to") == to
        }
        if len(matches) > 1:
            raise PeerError(
                f"The id {ref!r} matches more than one message. Use more characters of the id."
            )
        return matches.pop() if matches else ref

    def _causal_parent(
        self, me: Peer, target: Peer, *, any_outcome: bool = False
    ) -> dict[str, Any] | None:
        """The newest message from target to me in CAUSAL_WINDOW_S, which a send answers. With
        `any_outcome`, a message counts whatever became of it: the sender of a remote message
        reports the outcomes of messages sent to it, so it must not choose what counts."""
        now = self.clock()
        received = [
            e
            for e in self.ledger.latest()
            if e.get("from") == target.id
            and e.get("to") == me.id
            and "hop" in e
            and (any_outcome or e.get("outcome") in SENT_OUTCOMES)
            and now - float(e.get("sent_at", 0.0)) < CAUSAL_WINDOW_S
        ]
        return max(received, key=lambda e: float(e.get("sent_at", 0.0)), default=None)

    def _refused(
        self,
        me: Peer,
        to_id: str,
        to_name: str,
        kind: str,
        note: str,
        *,
        locked: bool = False,
    ) -> SendResult:
        """Return a refusal and record it, so refusals appear in the ledger and in `peers log`.

        A refusal record has its own id and no body. A record that cannot be written does not
        change the refusal.
        """
        entry = {
            "v": 1,
            "id": f"refused-{uuid.uuid4().hex}",
            "from": me.id,
            "from_name": me.name,
            "to": to_id,
            "to_name": to_name,
            "kind": kind,
            "sent_at": self.clock(),
            "outcome": "refused",
            "note": note,
        }
        try:
            if locked:
                self.ledger.append(entry)
            else:
                with self.ledger.locked():
                    self.ledger.append(entry)
        except OSError:
            pass
        return SendResult(None, to_name, "refused", note)

    def _unknown(self, target_ref: str, me: Peer | None) -> str:
        contested = self.registry.claimants(target_ref)
        if contested:
            return (
                f"More than one live session has the name {target_ref!r}: "
                f"{', '.join(sorted(p.name for p in contested))}. "
                "Send the message to one of these names."
            )
        remote = self.registry.remote_named(target_ref)
        if len(remote) > 1:
            return (
                f"More than one remote peer has the name {target_ref!r}: "
                f"{', '.join(sorted(p.name for p in remote))}. "
                "Send the message to one of these addresses."
            )
        peers = [*self.registry.live(), *self.registry.remote()]
        names = sorted(p.name for p in peers if me is None or p.id != me.id)
        return (
            f"No live peer has the name or id {target_ref!r}. "
            f"Live peers: {', '.join(names) or 'none'}."
        )

    def _send_one(
        self,
        me: Peer,
        target_ref: str,
        body: str,
        kind: str,
        urgency: str,
        *,
        broadcast: bool,
        msg_id: str | None = None,
        in_reply_to: str | None = None,
        thread: str | None = None,
        hop: int = 0,
        done: bool = False,
        parent: dict[str, Any] | None = None,
    ) -> SendResult:
        target = self.registry.resolve(target_ref)
        if target is None:
            return self._refused(me, target_ref, target_ref, kind, self._unknown(target_ref, me))
        if target.id == me.id:
            return self._refused(
                me,
                target.id,
                target.name,
                kind,
                "The target is this session. Send the message to a different peer.",
            )
        self._enrich(target)
        if target.remote_host:
            # The link loop ends stale messages only while it runs, and a sleeping machine runs
            # none, so a send ends them too before a new one waits behind them. A caller that
            # cannot write, such as a sandbox, still sends: the next writer ends them.
            with contextlib.suppress(OSError):
                self.expire_outbox(target.remote_host)
        if in_reply_to is None:
            parent = self._causal_parent(me, target)
            if parent is not None:
                thread = str(parent.get("thread", parent["id"]))
                hop = self._next_hop(parent)
        if parent is not None and hop >= MAX_HOP:
            return self._refused(me, target.id, target.name, kind, self._loop_refusal(parent))
        try:
            msg = new_message(
                me,
                target,
                body,
                kind,
                urgency,
                in_reply_to=in_reply_to,
                thread=thread,
                hop=hop,
                broadcast=broadcast,
                msg_id=msg_id,
                done=done,
                # The other machine counts the thread itself and learns of the reset from this.
                loop_reset=parent is not None and self._reset_since(parent),
            )
        except EnvelopeError as exc:
            return self._refused(me, target.id, target.name, kind, str(exc))
        return self._admit(me, msg, target)

    def _admit(self, me: Peer, msg: Message, target: Peer) -> SendResult:
        """Apply the limits to msg, record it, and start its delivery. The sender can be on the
        other side of a bridge, whose own limits this side does not trust."""
        kind = msg.kind
        # The lock covers only the checks and the "sending" record. Delivery can take tens of
        # seconds and runs outside it. The record makes a retry of this id a duplicate even if
        # this process ends during delivery.
        with self.ledger.locked():
            if self.ledger.find(msg.id) is not None:
                return SendResult(
                    msg.id,
                    target.name,
                    "refused",
                    "This message id is in the ledger. The message was sent before. Do not resend.",
                )
            now = self.clock()
            # The rate limit applies to new threads. In a running thread, the hop limit stops
            # fast loops, and this cap stops one sender from flooding the thread.
            starts_thread = msg.thread == msg.id
            recent = self.ledger.count_recent(
                me.id, target.id, RATE_WINDOW_S, now, new_threads_only=True
            )
            in_thread = self.ledger.count_in_thread(me.id, msg.thread, RATE_WINDOW_S, now)
            if not starts_thread and in_thread >= THREAD_LIMIT:
                return self._refused(
                    me,
                    target.id,
                    target.name,
                    kind,
                    f"flood limit: you sent {THREAD_LIMIT} messages in this thread in 10 "
                    "minutes. Wait, or ask the user. " + NO_DETOUR,
                    locked=True,
                )
            if starts_thread and recent >= RATE_LIMIT:
                return self._refused(
                    me,
                    target.id,
                    target.name,
                    kind,
                    f"rate limit: {RATE_LIMIT} new threads to this peer in 10 minutes. "
                    "Reply in an open thread, wait, or ask the user. " + NO_DETOUR,
                    locked=True,
                )
            # The status can change between resolve() and the lock; a Stop hook changes it
            # under this lock, so the inbox decision sees the status that the hook wrote.
            # A raw read: the live view would run ps under the lock. The name stays the one that
            # resolve() gave.
            try:
                fresh = self.registry.read(target.id)
            except UnreadableRecord:
                fresh = None  # decide by the record that resolve() read
            if fresh is not None:
                if target.status == "paused" and _same(fresh, target):
                    # The live view saw this registration's process exit while the Claude app
                    # keeps the session; the stored status can still say idle.
                    fresh.status = "paused"
                fresh.name, fresh.auto_name = target.name, target.auto_name
                target = fresh
            target = self._enrich(target)
            to_inbox = bool(target.remote_host) or _wants_inbox(target, msg)
            try:
                self.ledger.append(
                    msg.to_json()
                    | {
                        "sent_at": now,
                        "outcome": "pending" if to_inbox else "sending",
                        "note": _pending_note(target) if to_inbox else "",
                    }
                )
                if target.remote_host:
                    self.outbox(target.remote_host).put(OUTBOX, msg.to_json() | {"queued_at": now})
                elif to_inbox:
                    # A hook renders the waiting messages itself. peermesh 0.2.1 and older
                    # read `rendered`, so the record keeps it for a session whose hooks run
                    # an older version after a rollback.
                    self.inbox.put(
                        target.id,
                        msg.to_json()
                        | {"rendered": render([msg], target.runtime, tools=target.has_tools)},
                    )
            except OSError:
                return SendResult(
                    None,
                    target.name,
                    "refused",
                    "The ledger or the inbox cannot be written. The message was not sent.",
                )
        if to_inbox:
            return SendResult(msg.id, target.name, "pending", _pending_note(target))
        return self._deliver_native(target, msg, after_completion=_can_reopen(target, msg))

    def outbox(self, host: str) -> Inbox:
        """The messages that wait for the bridge to `host`."""
        return Inbox(paths.bridge_dir(host))

    def ingest(self, sender: Peer, record: Mapping[str, Any]) -> SendResult:
        """Deliver a message that arrived over a bridge to a session of this machine. The record
        passes the same checks as a local send, and its thread and hop come from this ledger:
        the limits rest on them, so the other machine does not get to name them. A message that
        this machine has already taken gives its recorded outcome, so a resend after a lost
        answer delivers nothing twice. Only a local session can be the target: a bridge does not
        relay."""
        msg_id, to, kind = str(record["id"]), str(record["to"]), str(record["kind"])
        with self.ledger.locked():
            known = self.ledger.find(msg_id)
            if known is not None:
                # The other machine knows the id of each message that this machine sent it.
                if (known.get("from"), known.get("to")) != (sender.id, to):
                    return SendResult(msg_id, to, "refused", "This message id is in use.")
                if known.get("outcome") == "pending":
                    # The ledger is written first, so a failed or interrupted inbox write leaves
                    # a pending record with no file. A hook marks the record when it takes a file.
                    if msg_id not in {item.id for item in self.inbox.waiting(to)}:
                        try:
                            self.inbox.put(to, known)
                        except OSError:
                            return SendResult(msg_id, to, "refused", "The inbox cannot be written.")
                return SendResult(msg_id, to, str(known.get("outcome")), str(known.get("note", "")))
        target = next((p for p in self.local_peers() if p.id == to), None)
        if target is None:
            return self._refused(sender, to, to, kind, self._unknown(to, None))
        in_reply_to = record.get("in_reply_to")
        parent = self.ledger.find(in_reply_to) if in_reply_to else None
        if in_reply_to and (
            parent is None or (parent.get("from"), parent.get("to")) != (target.id, sender.id)
        ):
            note = "This reply answers no message from this session to the sender."
            return self._refused(sender, target.id, target.name, kind, note)
        latest = self._causal_parent(sender, target, any_outcome=True)
        parent = parent or latest
        # The owner of the other machine reset the count there. This machine takes its word,
        # as it takes the sender's host from the connection.
        loop_reset = record.get("loop_reset") is True
        hops = [] if loop_reset else [(self._next_hop(p), p) for p in (parent, latest) if p]
        hop, counted = max(hops, key=lambda h: h[0], default=(0, None))
        if counted is not None and hop >= MAX_HOP:
            return self._refused(sender, target.id, target.name, kind, self._loop_refusal(counted))
        try:
            msg = new_message(
                sender,
                target,
                record["body"],
                kind,
                record["urgency"],
                in_reply_to=in_reply_to,
                thread=str(parent.get("thread", parent["id"])) if parent else None,
                hop=hop,
                loop_reset=loop_reset,
                broadcast=record["broadcast"],
                msg_id=msg_id,
                done=record["done"],
                # A bridge can hold a message for hours, and the receiver sees its age.
                sent=sent_time(record.get("ts"), datetime.now(UTC)),
            )
        except EnvelopeError as exc:
            return self._refused(sender, target.id, target.name, kind, str(exc))
        return self._admit(sender, msg, target)

    def settle(self, host: str, item: Waiting, outcome: str, note: str) -> None:
        """Record what became of one message in the outbox of `host`, and remove it. A message that
        another process settled first keeps that outcome."""
        with self.ledger.locked():
            if not item.path.exists():
                return
            self.ledger.append(
                {"id": item.id, "outcome": outcome, "note": note, "at": self.clock()}
            )
            self.outbox(host).done([item])

    def expire_outbox(self, host: str, *, every: bool = False) -> None:
        """End the outbox messages that went stale, or `every` message when the bridge stops."""
        now = self.clock()
        for item in self.outbox(host).waiting(OUTBOX):
            if every or now - float(item.record.get("queued_at", 0.0)) >= OUTBOX_TTL_S:
                self.settle(host, item, "undelivered", f"The bridge to {host} did not send it.")

    def _deliver_native(self, target: Peer, msg: Message, *, after_completion: bool) -> SendResult:
        rendered = render(
            [msg],
            target.runtime,
            short_ids=accepts_short_ids(target),
            ending="after_completion" if after_completion else None,
            tools=target.has_tools,
        )
        outcome = self.transports[target.runtime].deliver(target, rendered, msg)
        ended = outcome.offline and _ended(target)
        if ended:
            # The record ends only if it is still the registration that the send tried.
            self.retire(target.id, target)
        entry = {"id": msg.id, "outcome": outcome.status, "note": outcome.note, "at": self.clock()}
        try:
            with self.ledger.locked():
                if outcome.offline and not ended and self._hold(target, msg):
                    return SendResult(msg.id, target.name, "pending", SOCKET_GONE_NOTE)
                self.ledger.append(entry)
        except OSError:
            return SendResult(
                msg.id, target.name, outcome.status, "submitted, not recorded, do not resend"
            )
        return SendResult(msg.id, target.name, outcome.status, outcome.note)

    def _hold(self, target: Peer, msg: Message) -> bool:
        """Put msg in the inbox of a running session whose socket refused it, for its hooks to
        deliver, and record it as pending. False when the session runs no inbox hooks, when its
        registration changed after the send, or when the inbox cannot be written. The caller
        holds the ledger lock, under which a SessionEnd hook retires a registration."""
        if "inbox" not in target.capabilities:
            return False
        try:
            fresh = self.registry.read(target.id)
        except UnreadableRecord:
            return False
        if fresh is None or not _same(fresh, target):
            return False
        # The ledger is written first, as in `_admit`: a pending record with no file is one that
        # a resend over the bridge repairs.
        self.ledger.append(
            {"id": msg.id, "outcome": "pending", "note": SOCKET_GONE_NOTE, "at": self.clock()}
        )
        try:
            self.inbox.put(
                target.id,
                msg.to_json() | {"rendered": render([msg], target.runtime, tools=target.has_tools)},
            )
        except OSError:
            return False
        return True

    def take_waiting(self, peer: Peer) -> list[Waiting]:
        """Claim the inbox of peer. The caller holds the ledger lock."""
        return self.inbox.claim(peer.id)

    def record_injected(self, items: list[Waiting], via: str) -> None:
        """Record that a hook put items into the model context. The caller holds the lock."""
        for item in items:
            self.ledger.append(
                {"id": item.id, "outcome": "injected", "via": via, "at": self.clock()}
            )
        self.inbox.done(items)

    def hand_to_native(self, items: list[Waiting]) -> None:
        """Move claimed items from the inbox to the native path. The caller holds the lock.

        Each item is recorded as "sending" and leaves the inbox before any delivery starts, so
        a hook that stops during `wake` leaves an unfinished send, never a message to replay.
        """
        for item in items:
            self.ledger.append(
                {"id": item.id, "outcome": "sending", "note": "native wake", "at": self.clock()}
            )
        self.inbox.done(items)

    def wake(self, peer: Peer, items: list[Waiting]) -> None:
        """Deliver items that `hand_to_native` took, which starts a new turn of peer.

        Call this without the ledger lock: each delivery records its own outcome.
        """
        for item in items:
            self._deliver_native(peer, Message.from_json(item.record), after_completion=True)

    def expire_inbox(self, peer_id: str, *, locked: bool = False) -> None:
        """Mark the waiting messages of an ended session as undelivered, and remove its inbox.
        `locked` is True when the caller holds the ledger lock."""
        if not locked:
            with self.ledger.locked():
                self.expire_inbox(peer_id, locked=True)
            return
        for item in self.inbox.remove(peer_id):
            self.ledger.append(
                {
                    "id": item.id,
                    "outcome": "undelivered",
                    "note": "The peer session ended before a hook injected the message.",
                    "at": self.clock(),
                }
            )

    def track(self, msg_id: str) -> dict[str, Any]:
        """The delivery history of one message and the replies to it."""
        msg_id = self.full_id(msg_id)
        record = self.ledger.find(msg_id)
        if record is None:
            raise PeerError(f"No message with id {msg_id!r} is in the ledger.")
        host, _, rest = str(record.get("to", "")).partition("/")
        if rest and record.get("outcome") == "pending":
            # No link process can run to end a message that waited too long. A caller that
            # cannot write, such as a sandbox, still reads the history.
            with contextlib.suppress(OSError):
                self.expire_outbox(host)
            record = self.ledger.find(msg_id) or record
        history = [
            {"outcome": e["outcome"], "at": e.get("at", e.get("sent_at")), "via": e.get("via")}
            for e in self.ledger.entries()
            if e.get("id") == msg_id and "outcome" in e
        ]
        replies = [
            e
            for e in self.ledger.latest()
            if e.get("in_reply_to") == msg_id and e.get("outcome") in SENT_OUTCOMES
        ]
        if any(r.get("done") for r in replies):
            state = "acted: the peer replied and reports that the requested work is complete"
        elif replies:
            state = "acknowledged: the peer replied"
        else:
            outcome = str(record.get("outcome", ""))
            state = STATES.get(outcome, outcome)
        result: dict[str, Any] = {
            "id": msg_id,
            "to": record.get("to_name"),
            "kind": record.get("kind"),
            "state": state,
            "history": history,
            "replies": [
                {"id": r["id"], "done": bool(r.get("done")), "body": str(r.get("body", ""))[:200]}
                for r in replies
            ],
        }
        # A delivery note can say that the peer holds the message until a person acts, as
        # Codex does for an interrupted thread. A reply shows that the peer has it.
        if not replies and record.get("note"):
            result["note"] = str(record["note"])
        return result


def accepts_short_ids(receiver: Peer) -> bool:
    """True when the receiver can reply with the short id of a message.

    A Codex agent starts `peers` for each reply, so it runs the installed version. A Claude
    Code session keeps one MCP server process from its start, which can be an older version
    that knows only full ids. A server that resolves short ids writes the state file.
    """
    return receiver.runtime == "codex" or paths.state_file(receiver.id, SHORT_IDS).exists()


def announce_short_ids(peer: Peer) -> None:
    """Record that the process of peer resolves short ids.

    The fact has its own file: a write of the registry record from a long-lived process can
    replace a status that a hook wrote a moment before.
    """
    marker = paths.state_file(peer.id, SHORT_IDS)
    if not marker.exists():
        paths.ensure_private_dir(marker.parent)
        marker.touch(mode=0o600)


def _wants_inbox(target: Peer, msg: Message) -> bool:
    """True when a hook of the target, not the native inbox, delivers the message.

    A busy target gets the message at its next tool call. An idle target gets information at
    its next prompt, so information never opens a new turn. A request to an idle target starts
    a turn through the native path. An urgent request to Codex uses the native path, except on
    a busy session that cannot be steered, where the next tool call is the fastest way in. An
    urgent request to Claude follows the rules of a request, because Claude Code has no
    interrupt that spares an open prompt. A Claude session that waits at a prompt gets each
    message from a hook after the prompt.
    """
    if target.status == "paused" or _waits_at_prompt(target):
        return True
    if "inbox" not in target.capabilities:
        return False
    if msg.urgency == "now" and target.runtime == "codex":
        return target.host != "daemon" and target.status == "busy"
    return target.status == "busy" or msg.kind == "info"


def _waits_at_prompt(target: Peer) -> bool:
    """True when Claude Code shows that the session waits for its user, at a permission prompt or
    a question. A message on its socket waits in Claude Code's own queue, where peermesh cannot
    see it, so the message waits in the inbox for a hook after the prompt."""
    if target.runtime != "claude" or target.remote_host or target.status == "paused":
        return False
    data = claude_session(target.pid)
    if data is None or data.get("status") != "waiting":
        return False
    # A hook event after the change is newer: the user answered, and the turn went on.
    changed = data.get("statusUpdatedAt")
    return not isinstance(changed, int | float) or changed / 1000 >= target.last_seen


def _ended(target: Peer) -> bool:
    """True when a target that refused a delivery has ended: Codex said that its thread has no
    rollout, or ps says that its process exited. A socket that refuses a connection while its
    process runs does not end the session."""
    if target.runtime == "codex":
        return True
    try:
        return not is_alive(target)
    except ProcessCheckError:
        return False


def _same(record: Peer, seen: Peer) -> bool:
    """True when record is the registration that was read as seen: its generation and owner."""
    return record.generation == seen.generation and owner(record) == owner(seen)


def _pending_note(target: Peer) -> str:
    if target.remote_host:
        if target.status == "offline":
            return BRIDGE_DOWN.format(host=target.remote_host)
        return BRIDGE_NOTE
    if target.status == "paused":
        return PAUSED_NOTE
    return PROMPT_NOTE if _waits_at_prompt(target) else PENDING_NOTE


def _can_reopen(target: Peer, msg: Message) -> bool:
    """True when a native delivery can start a turn after the target finished its task."""
    return target.status == "idle" and msg.kind != "info"
