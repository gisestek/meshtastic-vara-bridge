from __future__ import annotations

import logging
import threading
from typing import Callable

from pubsub import pub

from .config import MeshtasticConfig

logger = logging.getLogger(__name__)

MessageHandler = Callable[[str, str], None]  # (sender_id_or_name, text)


class MeshtasticLink:
    """Wraps a Meshtastic serial or TCP interface and exposes a simple
    send/receive API for text messages.
    """

    def __init__(self, cfg: MeshtasticConfig, on_message: MessageHandler):
        self._cfg = cfg
        self._on_message = on_message
        self._iface = None
        self._lock = threading.Lock()

    def connect(self) -> None:
        import meshtastic
        import meshtastic.serial_interface
        import meshtastic.tcp_interface

        if self._cfg.host:
            logger.info("Connecting to Meshtastic node over TCP: %s", self._cfg.host)
            self._iface = meshtastic.tcp_interface.TCPInterface(hostname=self._cfg.host)
        else:
            logger.info(
                "Connecting to Meshtastic node over serial: %s",
                self._cfg.serial_port or "(auto-detect)",
            )
            self._iface = meshtastic.serial_interface.SerialInterface(
                devPath=self._cfg.serial_port
            )

        pub.subscribe(self._on_receive, "meshtastic.receive.text")
        pub.subscribe(self._on_any_packet, "meshtastic.receive")
        pub.subscribe(self._on_connection_established, "meshtastic.connection.established")
        pub.subscribe(self._on_connection_lost, "meshtastic.connection.lost")

    def close(self) -> None:
        if self._iface is not None:
            self._iface.close()
            self._iface = None

    def send_text(self, text: str) -> None:
        if self._iface is None:
            raise RuntimeError("Meshtastic interface is not connected")
        logger.info("Mesh send: %s", text)
        with self._lock:
            self._iface.sendText(text)

    def _sender_label(self, packet: dict) -> str:
        """Best-effort human-readable identifier for the sending node:
        prefer its short name, fall back to the raw node ID.
        """
        from_id = packet.get("fromId")
        if from_id and self._iface is not None:
            node = self._iface.nodes.get(from_id) if self._iface.nodes else None
            short_name = (node or {}).get("user", {}).get("shortName")
            if short_name:
                return short_name
        return from_id or "unknown"

    def _on_any_packet(self, packet: dict, interface) -> None:
        portnum = (packet.get("decoded") or {}).get("portnum", "?")
        sender = self._sender_label(packet)
        logger.info(
            "Mesh packet from %s: portnum=%s rssi=%s snr=%s",
            sender,
            portnum,
            packet.get("rxRssi"),
            packet.get("rxSnr"),
        )

    def _on_connection_established(self, interface, topic=None) -> None:
        logger.info("Meshtastic interface connection established")

    def _on_connection_lost(self, interface, topic=None) -> None:
        logger.warning("Meshtastic interface connection lost")

    def _on_receive(self, packet: dict, interface) -> None:
        try:
            text = packet["decoded"]["text"]
        except (KeyError, TypeError):
            return
        sender = self._sender_label(packet)
        logger.info("Mesh text message from %s: %s", sender, text)
        # This runs on the meshtastic library's own reader thread; never
        # let a failure handling/forwarding this message propagate into
        # it and potentially kill it silently (no console in a
        # --noconsole build to show the traceback).
        try:
            self._on_message(sender, text)
        except Exception:
            logger.exception("on_message callback raised for message from %s", sender)
