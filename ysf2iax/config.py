from dataclasses import dataclass, field
from pathlib import Path
import re
import tomllib


class ConfigError(ValueError):
    """Invalid gateway settings."""


@dataclass(frozen=True)
class YsfConfig:
    bind: str = "0.0.0.0"
    port: int = 42000
    rx_timeout: float = 1.5
    max_tx: float = 180
    ptt_lead: float = 0.08
    ptt_tail: float = 0.10
    bidirectional: bool = False
    dg_id: int = 0


@dataclass(frozen=True)
class IaxConfig:
    host: str
    port: int
    node: str
    username: str
    callsign: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class Config:
    ysf: YsfConfig
    iax2: IaxConfig
    vocoder_library: str | None
    encoder_library: str | None = None


def _table(data, name):
    table = data.get(name, {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{name}] must be a table")
    return table


def _string(table, key, default=None):
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key} must be a non-empty string")
    return value


def _integer(table, key, default, minimum, maximum):
    value = table.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ConfigError(f"{key} must be an integer from {minimum} to {maximum}")
    return value


def _password(iax, directory):
    if "password_file" in iax:
        if "password" in iax:
            raise ConfigError("set either iax2.password or iax2.password_file")
        path = directory / _string(iax, "password_file")
        value = path.read_text(encoding="utf-8").rstrip("\r\n")
        if not value or "\n" in value or "\r" in value:
            raise ConfigError("iax2.password_file must contain one non-empty line")
        return value
    return _string(iax, "password")


def _library_path(table, key, directory):
    if key not in table:
        return None
    return str((directory / _string(table, key)).resolve())


def load_config(path: Path) -> Config:
    with path.open("rb") as file:
        data = tomllib.load(file)

    ysf = _table(data, "ysf")
    iax = _table(data, "iax2")
    vocoder = _table(data, "vocoder")
    timeout = _integer(ysf, "rx_timeout_ms", 1500, 200, 10000)
    lead = _integer(ysf, "ptt_lead_ms", 80, 0, min(300, timeout - 1))
    node = _string(iax, "node")
    callsign = _string(iax, "callsign").upper()
    if not re.fullmatch(r"[0-9]+", node):
        raise ConfigError("iax2.node must contain digits")
    if not re.fullmatch(r"[A-Z0-9/-]{1,10}", callsign) or callsign == node:
        raise ConfigError("iax2.callsign must be a radio callsign distinct from the Hub node")

    encoder_library = _library_path(vocoder, "encoder_library", path.parent)
    bidirectional = ysf.get("bidirectional", encoder_library is not None)
    if not isinstance(bidirectional, bool):
        raise ConfigError("ysf.bidirectional must be true or false")

    return Config(
        ysf=YsfConfig(
            bind=_string(ysf, "bind", "0.0.0.0"),
            port=_integer(ysf, "port", 42000, 1, 65535),
            rx_timeout=timeout / 1000,
            max_tx=_integer(ysf, "max_tx_seconds", 180, 1, 3600),
            ptt_lead=lead / 1000,
            ptt_tail=_integer(ysf, "ptt_tail_ms", 100, 0, 500) / 1000,
            bidirectional=bidirectional,
            dg_id=_integer(ysf, "dg_id", 0, 0, 99),
        ),
        iax2=IaxConfig(
            host=_string(iax, "host"),
            port=_integer(iax, "port", 4569, 1, 65535),
            node=node,
            username=_string(iax, "username"),
            callsign=callsign,
            password=_password(iax, path.parent),
        ),
        vocoder_library=_library_path(vocoder, "library", path.parent),
        encoder_library=encoder_library,
    )
