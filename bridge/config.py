from __future__ import annotations

from dataclasses import dataclass, field

import yaml


@dataclass
class MeshtasticConfig:
    serial_port: str | None = None
    host: str | None = None
    whitelist: list[str] = field(default_factory=list)


@dataclass
class VaraConfig:
    host: str = "127.0.0.1"
    cmd_port: int = 8300
    data_port: int = 8301
    mycall: str = ""
    remote_call: str = ""
    whitelist: list[str] = field(default_factory=list)
    reconnect_delay_seconds: int = 30
    # Exactly one side of a link should be the caller (sends CONNECT);
    # the other should be a listener (LISTEN ON only). If both sides
    # call simultaneously, they can both end up transmitting at once and
    # never hear each other.
    initiate_connect: bool = True


@dataclass
class FramingConfig:
    style: str = "tag"
    mesh_to_hf_tag: str = "MESH"
    hf_to_mesh_tag: str = "HF"
    # If set, a message must contain this keyword/passphrase (case-
    # insensitive) to be forwarded in that direction; the keyword itself
    # is stripped out of the body before forwarding. Empty = no gate.
    mesh_to_hf_keyword: str = ""
    hf_to_mesh_keyword: str = ""


@dataclass
class DirectionConfig:
    mesh_to_hf: bool = True
    hf_to_mesh: bool = True


@dataclass
class LoggingConfig:
    level: str = "INFO"
    file: str | None = None


@dataclass
class Config:
    meshtastic: MeshtasticConfig
    vara: VaraConfig
    framing: FramingConfig
    direction: DirectionConfig
    logging: LoggingConfig

    @staticmethod
    def load(path: str) -> "Config":
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        mesh_raw = raw.get("meshtastic", {}) or {}
        if mesh_raw.get("serial_port") and mesh_raw.get("host"):
            raise ValueError(
                "meshtastic: set only one of 'serial_port' or 'host', not both"
            )

        vara_raw = raw.get("vara", {}) or {}
        if not vara_raw.get("mycall") or not vara_raw.get("remote_call"):
            raise ValueError("vara: 'mycall' and 'remote_call' are required")

        return Config(
            meshtastic=MeshtasticConfig(**mesh_raw),
            vara=VaraConfig(**vara_raw),
            framing=FramingConfig(**(raw.get("framing", {}) or {})),
            direction=DirectionConfig(**(raw.get("direction", {}) or {})),
            logging=LoggingConfig(**(raw.get("logging", {}) or {})),
        )
