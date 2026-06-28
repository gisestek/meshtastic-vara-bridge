from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from typing import Callable

from . import MESSAGE, __version__, framing
from .config import Config, DirectionConfig, FramingConfig
from .meshtastic_link import MeshtasticLink
from .vara_link import VaraLink

logger = logging.getLogger(__name__)


def _setup_logging(level: str, file: str | None) -> None:
    handlers = [logging.StreamHandler()]
    if file:
        handlers.append(logging.FileHandler(file))
    if level.upper() == "MESSAGES":
        effective_level = MESSAGE
    else:
        effective_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=effective_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        handlers=handlers,
    )


def _allowed(identifier: str, whitelist: list[str]) -> bool:
    return not whitelist or identifier in whitelist


class Bridge:
    def __init__(
        self,
        cfg: Config,
        on_vara_status=None,
        mesh_whitelist_provider: Callable[[], list[str]] | None = None,
        vara_whitelist_provider: Callable[[], list[str]] | None = None,
    ):
        self._cfg = cfg
        self._mesh = MeshtasticLink(cfg.meshtastic, self._on_mesh_message)
        self._vara = VaraLink(cfg.vara, self._on_vara_message, on_status=on_vara_status)
        # Whitelists are looked up via these providers on every message,
        # so a caller (e.g. the GUI) can edit them live without a
        # reconnect. Default to the static config snapshot for plain
        # CLI usage.
        self._mesh_whitelist_provider = mesh_whitelist_provider or (
            lambda: self._cfg.meshtastic.whitelist
        )
        self._vara_whitelist_provider = vara_whitelist_provider or (
            lambda: self._cfg.vara.whitelist
        )

    def start(self) -> None:
        self.connect_mesh()
        self.connect_vara()

    def stop(self) -> None:
        self.disconnect_mesh()
        self.disconnect_vara()

    def connect_mesh(self) -> None:
        self._mesh.connect()

    def disconnect_mesh(self) -> None:
        self._mesh.close()

    def connect_vara(self, initiate_connect: bool | None = None) -> None:
        self._vara.start(initiate_connect=initiate_connect)

    def disconnect_vara(self) -> None:
        self._vara.stop()

    def update_framing(
        self,
        mesh_to_hf_tag: str,
        hf_to_mesh_tag: str,
        mesh_to_hf_keyword: str,
        hf_to_mesh_keyword: str,
    ) -> None:
        """Apply new framing tags/keywords live, no reconnect needed."""
        self._cfg.framing = FramingConfig(
            style=self._cfg.framing.style,
            mesh_to_hf_tag=mesh_to_hf_tag,
            hf_to_mesh_tag=hf_to_mesh_tag,
            mesh_to_hf_keyword=mesh_to_hf_keyword,
            hf_to_mesh_keyword=hf_to_mesh_keyword,
        )
        logger.log(
            MESSAGE,
            "Framing settings applied: mesh_to_hf_tag=%r hf_to_mesh_tag=%r "
            "mesh_to_hf_keyword=%r hf_to_mesh_keyword=%r",
            mesh_to_hf_tag,
            hf_to_mesh_tag,
            mesh_to_hf_keyword,
            hf_to_mesh_keyword,
        )

    def update_direction(self, mesh_to_hf: bool, hf_to_mesh: bool) -> None:
        """Apply new direction toggles live, no reconnect needed."""
        self._cfg.direction = DirectionConfig(mesh_to_hf=mesh_to_hf, hf_to_mesh=hf_to_mesh)
        logger.log(
            MESSAGE, "Direction settings applied: mesh_to_hf=%s hf_to_mesh=%s",
            mesh_to_hf, hf_to_mesh,
        )

    def send_to_vara(self, text: str) -> None:
        """Send an operator-authored message straight out over VARA HF,
        bypassing the mesh whitelist/keyword gate (this didn't come from
        the mesh side, so those checks don't apply).
        """
        framed = framing.wrap(self._cfg.framing.mesh_to_hf_tag, text)
        logger.log(MESSAGE, "PASSED Mesh -> HF (manual): %s", framed)
        self._send_to_vara_safe(framed)

    def send_to_mesh(self, text: str) -> None:
        """Send an operator-authored message straight into the mesh,
        bypassing the VARA whitelist/keyword gate.
        """
        framed = framing.wrap(self._cfg.framing.hf_to_mesh_tag, text)
        logger.log(MESSAGE, "PASSED HF -> Mesh (manual): %s", framed)
        self._send_to_mesh_safe(framed)

    def _on_mesh_message(self, sender: str, text: str) -> None:
        if not self._cfg.direction.mesh_to_hf:
            return
        if not _allowed(sender, self._mesh_whitelist_provider()):
            logger.log(MESSAGE, "REJECTED mesh message from %s: not on whitelist", sender)
            return
        keyword = self._cfg.framing.mesh_to_hf_keyword
        stripped = framing.strip_keyword(text, keyword)
        if stripped is None:
            logger.log(
                MESSAGE,
                "REJECTED mesh message from %s: missing required keyword %r",
                sender,
                keyword,
            )
            return
        framed = framing.wrap(self._cfg.framing.mesh_to_hf_tag, stripped)
        logger.log(MESSAGE, "PASSED Mesh -> HF: %s", framed)
        self._send_to_vara_safe(framed)

    def _on_vara_message(self, text: str) -> None:
        if not self._cfg.direction.hf_to_mesh:
            return
        tag, body = framing.unwrap(text)
        sender = tag or self._cfg.vara.remote_call
        if not _allowed(sender, self._vara_whitelist_provider()):
            logger.log(MESSAGE, "REJECTED HF message from %s: not on whitelist", sender)
            return
        keyword = self._cfg.framing.hf_to_mesh_keyword
        stripped = framing.strip_keyword(body, keyword)
        if stripped is None:
            logger.log(
                MESSAGE, "REJECTED HF message from %s: missing required keyword %r", sender, keyword
            )
            return
        framed = framing.wrap(self._cfg.framing.hf_to_mesh_tag, stripped)
        logger.log(MESSAGE, "PASSED HF -> Mesh: %s", framed)
        self._send_to_mesh_safe(framed)

    def _send_to_vara_safe(self, framed: str) -> None:
        # A failure sending out one side must never propagate back into
        # the other side's read loop and tear down a healthy link.
        try:
            self._vara.send_text(framed)
        except Exception:
            logger.exception("Failed to send message to VARA HF")

    def _send_to_mesh_safe(self, framed: str) -> None:
        try:
            self._mesh.send_text(framed)
        except Exception:
            logger.exception("Failed to send message to Meshtastic")


def main() -> None:
    parser = argparse.ArgumentParser(description="Meshtastic <-> VARA HF bridge")
    parser.add_argument(
        "-c", "--config", default="config.yaml", help="path to config.yaml"
    )
    args = parser.parse_args()

    cfg = Config.load(args.config)
    _setup_logging(cfg.logging.level, cfg.logging.file)
    logger.info("Meshtastic <-> VARA HF bridge v%s", __version__)

    bridge = Bridge(cfg)
    bridge.start()
    logger.info("Bridge running. Press Ctrl+C to stop.")

    stop_requested = False

    def _handle_signal(signum, frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        while not stop_requested:
            time.sleep(1)
    finally:
        logger.info("Shutting down...")
        bridge.stop()


if __name__ == "__main__":
    sys.exit(main())
