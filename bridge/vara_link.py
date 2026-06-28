from __future__ import annotations

import logging
import socket
import threading
import time
from typing import Callable

from .config import VaraConfig

logger = logging.getLogger(__name__)

MessageHandler = Callable[[str], None]  # (text)
# state: "listening"|"connecting"|"connected"|"disconnected"
StatusHandler = Callable[[str], None]

# VARA HF TNC control protocol: line-oriented commands/responses on the
# command port, raw bytes on the data port once a link is CONNECTED.
# Confirmed against a real VARA HF session: it terminates every response
# with a bare CR ("\r"), not CRLF.
_LINE_TERMINATOR = b"\r"

_CONNECT_TIMEOUT_SECONDS = 120.0


def _sanitize(text: str) -> str:
    """Collapse embedded newlines so a multi-line message can't be split
    into multiple frames by the newline-delimited VARA data stream.
    """
    return " ".join(text.splitlines())


class VaraLink:
    """Maintains a VARA HF connection to a single remote callsign.

    After any disconnect, the link falls back to passive listening
    (LISTEN ON only) rather than continuing to dial out. Queuing an
    outgoing message while disconnected immediately escalates the
    current attempt to an active CONNECT instead of just being dropped.
    """

    def __init__(
        self,
        cfg: VaraConfig,
        on_message: MessageHandler,
        on_status: StatusHandler | None = None,
    ):
        self._cfg = cfg
        self._on_message = on_message
        self._on_status_cb = on_status or (lambda state: None)
        self._cmd_sock: socket.socket | None = None
        self._data_sock: socket.socket | None = None
        self._connected = threading.Event()
        # Set once a CONNECT attempt resolves, success or failure, so we
        # never block the full wait timeout on a result that already
        # arrived (e.g. an immediate DISCONNECTED/refusal).
        self._connect_outcome = threading.Event()
        self._connect_succeeded = False
        self._stop = threading.Event()
        self._send_lock = threading.Lock()
        self._initiate_connect = cfg.initiate_connect
        # Outgoing messages queued while not connected, flushed once the
        # link comes up. "wake" interrupts the listen-wait/reconnect
        # delay as soon as something is queued, so we don't sit on a
        # stale passive listen when there's traffic to send.
        self._pending: list[str] = []
        self._pending_lock = threading.Lock()
        self._wake = threading.Event()

    def _on_status(self, state: str) -> None:
        # The status callback may touch GUI state from this background
        # thread; never let it take down the link thread if it raises.
        try:
            self._on_status_cb(state)
        except Exception:
            logger.exception("on_status callback raised for state=%r", state)

    # -- lifecycle ---------------------------------------------------

    def start(self, initiate_connect: bool | None = None) -> None:
        """Start the link. initiate_connect=True dials out (Connect),
        False just listens for an incoming call (Listen); None uses the
        configured default. After the first attempt, any disconnect
        falls back to listening until a new outgoing message escalates
        it again.
        """
        self._initiate_connect = (
            self._cfg.initiate_connect if initiate_connect is None else initiate_connect
        )
        self._stop.clear()
        self._connected.clear()
        self._wake.clear()
        t = threading.Thread(target=self._run_forever, name="vara-link", daemon=True)
        t.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._send_disconnect()
        self._close_sockets()
        self._on_status("disconnected")

    def send_text(self, text: str) -> None:
        if self._connected.is_set() and self._data_sock is not None:
            with self._send_lock:
                data = _sanitize(text).encode("utf-8", errors="replace") + b"\n"
                logger.info("VARA data port -> %d bytes: %r", len(data), text)
                self._data_sock.sendall(data)
            return
        with self._pending_lock:
            self._pending.append(text)
        logger.info(
            "VARA link not connected; queued outgoing message and requesting connect: %r", text
        )
        self._wake.set()

    # -- internals -----------------------------------------------------

    def _run_forever(self) -> None:
        # Note: _wake is intentionally NOT cleared here. It's the signal
        # send_text() uses to request an active CONNECT; clearing it on
        # every loop entry would wipe out a request that arrived just
        # before _connect_once() got a chance to check it.
        while not self._stop.is_set():
            try:
                self._connect_once()
            except (OSError, TimeoutError) as exc:
                logger.warning("VARA HF connection attempt failed: %s", exc)
            except Exception:
                # Never let an unexpected bug silently kill this thread —
                # in a --noconsole build there's no console to print a
                # traceback to, so a dead thread here looks exactly like
                # "the link just stopped responding" with zero trace.
                logger.exception("Unexpected error in VARA HF connect attempt")
            self._send_disconnect()
            self._close_sockets()
            self._connected.clear()
            self._on_status("disconnected")
            # Fall back to passive listening after any disconnect; a new
            # outgoing message (via send_text -> _wake) escalates the
            # next attempt back to an active CONNECT.
            self._initiate_connect = False
            if self._stop.is_set():
                break
            with self._pending_lock:
                still_pending = bool(self._pending)
            if still_pending:
                # Don't sit out the full reconnect delay while a message
                # is waiting to go out.
                self._wake.set()
            self._wake.wait(timeout=self._cfg.reconnect_delay_seconds)

    def _connect_once(self) -> None:
        logger.info(
            "Connecting to VARA HF command port %s:%s", self._cfg.host, self._cfg.cmd_port
        )
        self._cmd_sock = socket.create_connection(
            (self._cfg.host, self._cfg.cmd_port), timeout=10
        )
        # create_connection's timeout applies to the connect() call only;
        # switch back to blocking mode so recv() doesn't time out once
        # the link goes idle (e.g. while CONNECTED with no traffic).
        self._cmd_sock.settimeout(None)
        logger.info("VARA command port connected")

        self._connect_outcome.clear()
        self._connect_succeeded = False

        cmd_reader = threading.Thread(
            target=self._read_command_loop, name="vara-cmd-reader", daemon=True
        )
        cmd_reader.start()

        self._send_command(f"MYCALL {self._cfg.mycall}")
        self._send_command("LISTEN ON")

        connect_sent = False
        deadline = None
        if self._initiate_connect:
            self._on_status("connecting")
            self._send_command(f"CONNECT {self._cfg.mycall} {self._cfg.remote_call}")
            connect_sent = True
            deadline = time.monotonic() + _CONNECT_TIMEOUT_SECONDS
            logger.info(
                "Waiting up to %ds for VARA HF connect outcome (mycall=%s, remote=%s)",
                int(_CONNECT_TIMEOUT_SECONDS),
                self._cfg.mycall,
                self._cfg.remote_call,
            )
        else:
            self._on_status("listening")
            logger.info(
                "Listening only; waiting for %s to call in (or an outgoing message to escalate)",
                self._cfg.remote_call,
            )

        while not self._stop.is_set():
            slice_timeout = 2.0
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.warning("Timed out waiting for VARA HF connect outcome")
                    return
                slice_timeout = min(slice_timeout, remaining)
            if self._connect_outcome.wait(timeout=slice_timeout):
                break
            if not connect_sent and self._wake.is_set():
                logger.info(
                    "Outgoing message pending; escalating to active CONNECT %s %s",
                    self._cfg.mycall,
                    self._cfg.remote_call,
                )
                self._on_status("connecting")
                self._send_command(f"CONNECT {self._cfg.mycall} {self._cfg.remote_call}")
                connect_sent = True
                deadline = time.monotonic() + _CONNECT_TIMEOUT_SECONDS
                self._wake.clear()
        else:
            return  # self._stop was set while waiting

        if not self._connect_succeeded:
            logger.warning("VARA HF connect attempt failed (got DISCONNECTED before CONNECTED)")
            return

        logger.info("Connecting to VARA HF data port %s:%s", self._cfg.host, self._cfg.data_port)
        self._data_sock = socket.create_connection(
            (self._cfg.host, self._cfg.data_port), timeout=10
        )
        self._data_sock.settimeout(None)
        logger.info("VARA data port connected; link is fully up")
        self._on_status("connected")
        self._flush_pending()
        self._read_data_loop()  # blocks until link drops
        logger.info("VARA data read loop ended; link is down")

    def _flush_pending(self) -> None:
        with self._pending_lock:
            pending, self._pending = self._pending, []
        self._wake.clear()
        for text in pending:
            with self._send_lock:
                data = _sanitize(text).encode("utf-8", errors="replace") + b"\n"
                logger.info("VARA data port -> %d bytes (queued): %r", len(data), text)
                self._data_sock.sendall(data)

    def _send_command(self, line: str) -> None:
        if self._cmd_sock is None:
            return
        logger.info("VARA cmd -> %s", line)
        try:
            self._cmd_sock.sendall(line.encode("ascii") + _LINE_TERMINATOR)
        except OSError as exc:
            logger.info("Failed to send VARA command %r: %s", line, exc)

    def _send_disconnect(self) -> None:
        """Politely tell VARA to drop the link, if we have a command
        socket open. Prevents VARA from believing it's still connected
        on a subsequent reconnect attempt.
        """
        if self._cmd_sock is not None:
            self._send_command("DISCONNECT")

    def _read_command_loop(self) -> None:
        assert self._cmd_sock is not None
        buf = b""
        try:
            while not self._stop.is_set():
                chunk = self._cmd_sock.recv(4096)
                if not chunk:
                    logger.info("VARA command socket closed by remote end")
                    break
                logger.debug("VARA cmd raw recv: %r", chunk)
                buf += chunk
                while _LINE_TERMINATOR in buf:
                    line, buf = buf.split(_LINE_TERMINATOR, 1)
                    self._handle_command_line(line.decode("ascii", errors="replace"))
        except OSError as exc:
            logger.info("VARA command reader stopped: %s", exc)
        finally:
            self._connected.clear()
            if not self._connect_outcome.is_set():
                self._connect_succeeded = False
                self._connect_outcome.set()

    def _handle_command_line(self, line: str) -> None:
        logger.info("VARA cmd <- %s", line)
        if line.startswith("CONNECTED"):
            logger.info("VARA HF link established: %s", line)
            self._connected.set()
            self._connect_succeeded = True
            self._connect_outcome.set()
        elif line.startswith("DISCONNECTED"):
            logger.info("VARA HF link dropped: %s", line)
            self._connected.clear()
            if not self._connect_outcome.is_set():
                self._connect_succeeded = False
                self._connect_outcome.set()
            self._on_status("disconnected")
        elif line.startswith(("PTT", "BUSY", "BUFFER")):
            logger.info("VARA status: %s", line)

    def _read_data_loop(self) -> None:
        assert self._data_sock is not None
        buf = b""
        try:
            while not self._stop.is_set() and self._connected.is_set():
                chunk = self._data_sock.recv(4096)
                if not chunk:
                    logger.info("VARA data socket closed by remote end")
                    break
                logger.info("VARA data port <- %d bytes: %r", len(chunk), chunk)
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.decode("utf-8", errors="replace").strip()
                    if text:
                        # A failure handling/forwarding this message must
                        # never take down this read loop / the VARA link.
                        try:
                            self._on_message(text)
                        except Exception:
                            logger.exception("on_message callback raised for %r", text)
        except OSError as exc:
            logger.info("VARA data reader stopped: %s", exc)

    def _close_sockets(self) -> None:
        for sock_attr in ("_cmd_sock", "_data_sock"):
            sock = getattr(self, sock_attr)
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                setattr(self, sock_attr, None)
