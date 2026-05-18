from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

from nimbus_bot.core.exceptions import ConfigError

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_LOG_DIR = _REPO_ROOT / "logs"

_PROD_REST = "https://external-api.kalshi.com/trade-api/v2"
_DEMO_REST = "https://external-api.demo.kalshi.co/trade-api/v2"
_PROD_WS = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
_DEMO_WS = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"


@dataclass(frozen=True, slots=True)
class NimbusSettings:
    """Runtime configuration loaded from the environment."""

    kalshi_api_key_id: str
    kalshi_private_key_pem: str
    kalshi_rest_host: str
    kalshi_ws_url: str
    log_dir: Path


def repo_root() -> Path:
    return _REPO_ROOT


def load_dotenv_files() -> None:
    """Load ``.env`` from the repository root if present."""
    env_path = _REPO_ROOT / ".env"
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def load_settings() -> NimbusSettings:
    """
    Load settings from the process environment (after ``load_dotenv_files``).

    Required:
    - ``KALSHI_API_KEY_ID``
    - ``KALSHI_PRIVATE_KEY_PATH`` (PEM file path) or ``KALSHI_PRIVATE_KEY_PEM``

    Optional:
    - ``KALSHI_USE_DEMO`` (``1``/``true`` for demo REST/WebSocket hosts)
    - ``NIMBUS_LOG_DIR`` (defaults to ``<repo>/logs``)
    """
    load_dotenv_files()

    log_dir = Path(os.environ.get("NIMBUS_LOG_DIR", str(_DEFAULT_LOG_DIR))).expanduser()
    use_demo = os.environ.get("KALSHI_USE_DEMO", "").strip().lower() in {"1", "true", "yes"}

    key_id = os.environ.get("KALSHI_API_KEY_ID", "").strip()
    if not key_id:
        raise ConfigError("KALSHI_API_KEY_ID is not set")

    key_path_raw = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "").strip()
    pem_inline = os.environ.get("KALSHI_PRIVATE_KEY_PEM", "").strip()
    if pem_inline:
        pem = pem_inline
    elif key_path_raw:
        pem = _read_private_key_pem(Path(key_path_raw).expanduser())
    else:
        raise ConfigError(
            "Set KALSHI_PRIVATE_KEY_PATH to a PEM file or provide KALSHI_PRIVATE_KEY_PEM"
        )

    return NimbusSettings(
        kalshi_api_key_id=key_id,
        kalshi_private_key_pem=pem,
        kalshi_rest_host=_DEMO_REST if use_demo else _PROD_REST,
        kalshi_ws_url=_DEMO_WS if use_demo else _PROD_WS,
        log_dir=log_dir,
    )


def setup_logging(
    log_dir: Path | None = None,
    *,
    level: int = logging.INFO,
    log_name: str = "nimbus",
) -> None:
    """
    Configure root logging with console + rotating file handlers (SDD).

    Safe to call more than once; duplicate handlers are not added for the same
    log file path.
    """
    root = logging.getLogger()
    root.setLevel(level)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)

    ld = log_dir or _DEFAULT_LOG_DIR
    ld.mkdir(parents=True, exist_ok=True)
    log_path = ld / f"{log_name}.log"

    log_resolved = str(log_path.resolve())
    for h in root.handlers:
        if isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", None):
            if str(h.baseFilename) == log_resolved:
                return
        if isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler):
            # Avoid duplicate console lines when setup_logging runs more than once.
            root.removeHandler(h)
            break

    fh = RotatingFileHandler(
        log_path,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)
    logger.info("Logging initialized (file=%s)", log_path)


def _read_private_key_pem(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Cannot read Kalshi private key file: {path}") from exc
    text = data.decode("utf-8")
    if "BEGIN" not in text or "PRIVATE KEY" not in text:
        raise ConfigError(f"File does not look like a PEM private key: {path}")
    return text
