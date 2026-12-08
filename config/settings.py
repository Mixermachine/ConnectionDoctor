"""Typed configuration for the ConnectionDoctor server.

Every knob is a ``CD_*`` environment variable. Defaults are deliberately boring and safe:
one replica's worth of work, load/mapping modes off, rate caps enforced at registration.

The one rule enforced in code rather than documented: ``CD_ADMIT_ALL`` is a *local development*
escape hatch. It is refused unless the API binds loopback (see ``validate_startup``).
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# --------------------------------------------------------------------------------------
# Mode catalogue. Rates and payloads come from plan §4.5.
# --------------------------------------------------------------------------------------

MODE_AUDIO = "audio"
MODE_VIDEO = "video"
MODE_SOAK = "soak"
MODE_CONTROL = "control"
MODE_MAPPING = "mapping"
MODE_LOAD = "load"
MODE_WS = "ws"

ALL_MODES: tuple[str, ...] = (
    MODE_AUDIO,
    MODE_VIDEO,
    MODE_SOAK,
    MODE_CONTROL,
    MODE_MAPPING,
    MODE_LOAD,
    MODE_WS,
)

DEFAULT_MODES: tuple[str, ...] = (MODE_AUDIO, MODE_CONTROL, MODE_WS)
"""Preset `diag`: what runs when nobody says otherwise."""

# Modes that carry UDP measurement streams. `control` is HTTPS/TCP, `mapping` paces the audio
# socket, `ws` is a TLS connection; only these three have a UDP stream of their own.
UDP_MODES: tuple[str, ...] = (MODE_AUDIO, MODE_VIDEO, MODE_SOAK, MODE_LOAD)

# Modes that must never auto-approve, per plan §4.8.
NEVER_AUTO_APPROVE: tuple[str, ...] = (MODE_LOAD, MODE_MAPPING)

PRESETS: dict[str, tuple[str, ...]] = {
    "diag": (MODE_AUDIO, MODE_CONTROL, MODE_WS),
    "meeting": (MODE_AUDIO, MODE_VIDEO, MODE_CONTROL, MODE_WS),
    "mapping": (MODE_AUDIO, MODE_CONTROL, MODE_WS, MODE_MAPPING),
    "load": (MODE_AUDIO, MODE_CONTROL, MODE_WS, MODE_LOAD),
    "video": (MODE_VIDEO, MODE_CONTROL, MODE_WS),
    "soak": (MODE_SOAK, MODE_CONTROL, MODE_WS),
}

# --------------------------------------------------------------------------------------
# Wire-format limits (plan §4.1). These are normative, not tunable.
# --------------------------------------------------------------------------------------

HEADER_LEN = 40
ECHO_TRAILER_LEN = 24
MAX_DATAGRAM = 1200
MAX_PAYLOAD = MAX_DATAGRAM - HEADER_LEN            # 1160
MAX_PAYLOAD_ECHO = MAX_DATAGRAM - HEADER_LEN - ECHO_TRAILER_LEN  # 1136
MAX_RATE_HZ_MEDIA = 50
MAX_RATE_HZ_BURST = 200
MAX_ECHO_GROWTH_BYTES = 64


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CD_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # -- identity / environment ------------------------------------------------
    environment: Literal["development", "production", "test"] = "production"
    version: str = "0.1.0"

    # -- HTTP API --------------------------------------------------------------
    api_host: str = "127.0.0.1"
    # 8180, not 8080: on the deployment node 8080 is Traefik's own entrypoint, and under hostNetwork
    # a declared containerPort is a host port. The chart sets this explicitly; the default here only
    # has to avoid the same trap locally.
    api_port: int = 8180
    api_enabled: bool = True

    # -- UDP measurement -------------------------------------------------------
    # Commit the running image was built from. `latest` is the image tag, so without this a result
    # cannot be tied to the code that produced it, and two iterations get silently pooled (D14).
    build_sha: str = "unknown"

    udp_enabled: bool = True
    udp_host: str = "0.0.0.0"
    udp_port: int = 8443
    udp_v6_enabled: bool = True
    # Receive buffer. Default favours *not* dropping: a burst that overflows the kernel queue is
    # indistinguishable from path loss at the application, so the instrument should be generous.
    # The Phase 1 gate deliberately sets this small to prove SO_RXQ_OVFL moves when it does overflow
    # (plan §6) — a counter nobody has ever seen increment is not a wired counter.
    udp_rcvbuf: int = 8 * 1024 * 1024

    # -- downlink (echo) -------------------------------------------------------
    # Replies per second per family, for the ECHO path. A ceiling exists so the measurement server
    # can never become an amplifier: it replies at most once per accepted request, and never faster
    # than this.
    echo_max_hz: float = 200.0

    # -- storage ---------------------------------------------------------------
    data_dir: Path = Path("data")
    db_busy_timeout_ms: int = 10000
    writer_queue_max: int = 20000
    writer_batch_max: int = 500
    writer_flush_interval_ms: int = 250

    # -- logging ---------------------------------------------------------------
    log_level: str = "INFO"
    log_file_name: str = "connectiondoctor.log"
    log_max_bytes: int = 10 * 1024 * 1024
    log_backup_count: int = 5

    # -- secrets (injected from the Kubernetes Secret; never written to disk) ---
    hmac_secret: str = Field(
        default="",
        description="Root key for per-session HKDF derivation (CD_HMAC_SECRET).",
    )
    bootstrap_admin_sha256: str = Field(
        default="",
        description=(
            "sha256 hex of the break-glass admin token (CD_BOOTSTRAP_ADMIN_SHA256). "
            "Valid only while zero active admin tokens exist in the registry."
        ),
    )

    # -- admission -------------------------------------------------------------
    admit_all: bool = Field(
        default=False,
        description=(
            "Local-development escape hatch: auto-arm a permissive grant at boot. "
            "Refused unless api_host is a loopback address."
        ),
    )
    default_grant_ttl_s: int = 3600
    max_grant_ttl_s: int = 24 * 3600
    grant_ttl_soak_s: int = 25 * 3600
    max_sessions_per_grant: int = 8
    max_sessions_global: int = 16

    # -- session limits --------------------------------------------------------
    session_duration_cap_s: int = 6 * 3600
    session_duration_cap_soak_s: int = 25 * 3600
    session_byte_budget: int = 8 * 1024**3
    session_pps_cap: int = 2000
    stream_pps_cap: int = 400
    register_rate_per_min: int = 10
    replay_window: int = 4096

    # -- retention -------------------------------------------------------------
    # Measurement data (buckets, gaps, ledgers). This is the window an ISP ticket can still be built
    # from, so it is shorter than the raw-upload window below.
    retention_days: int = 7
    retention_bytes: int = 5 * 1024**3
    retention_interval_s: int = 3600
    """Housekeeping interval. An hour, so a prune cannot plausibly land inside a measurement."""

    # Raw client uploads (queue deferred for v1, but the window is decided here).
    raw_retention_days: int = 14
    raw_retention_bytes: int = 20 * 1024**3

    # -- derived paths ---------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "connectiondoctor.sqlite3"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def api_binds_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.api_host).is_loopback
        except ValueError:
            # A hostname ("localhost") is treated as loopback only when it is exactly that;
            # anything else is a public bind.
            return self.api_host in {"localhost", "localhost.localdomain"}

    @field_validator("hmac_secret")
    @classmethod
    def _hmac_secret_length(cls, v: str) -> str:
        if v and len(v) < 32:
            raise ValueError("CD_HMAC_SECRET must be at least 32 characters when set")
        return v

    @field_validator("bootstrap_admin_sha256")
    @classmethod
    def _bootstrap_is_sha256(cls, v: str) -> str:
        if not v:
            return v
        v = v.strip().lower()
        if len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("CD_BOOTSTRAP_ADMIN_SHA256 must be 64 lowercase hex characters")
        return v

    # -- validation ------------------------------------------------------------
    def validate_startup(self) -> list[str]:
        """Hard errors that must abort startup, and soft warnings to log.

        Returns the warning list; raises ``ConfigError`` on the first hard error.
        """
        if self.environment != "development":
            if not self.hmac_secret:
                raise ConfigError("CD_HMAC_SECRET is required outside development")
            if not self.bootstrap_admin_sha256:
                raise ConfigError(
                    "CD_BOOTSTRAP_ADMIN_SHA256 is required outside development "
                    "(it is the only way to create the first admin token)"
                )
        if self.admit_all and not self.api_binds_loopback:
            raise ConfigError(
                "CD_ADMIT_ALL is a local-development escape hatch and is refused when the API "
                f"binds {self.api_host!r}. Bind loopback, or arm a grant with `cli.py arm`."
            )

        warnings: list[str] = []
        if self.environment == "development" and not self.hmac_secret:
            warnings.append(
                "CD_HMAC_SECRET unset in development: using an ephemeral per-process key, "
                "registrations will not survive a restart"
            )
        if self.default_grant_ttl_s > self.max_grant_ttl_s:
            warnings.append("CD_DEFAULT_GRANT_TTL_S exceeds CD_MAX_GRANT_TTL_S; clamping")
        if self.udp_port == self.api_port:
            raise ConfigError("CD_UDP_PORT and CD_API_PORT must differ")
        return warnings

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.log_dir, self.raw_dir):
            path.mkdir(parents=True, exist_ok=True)


class ConfigError(RuntimeError):
    """Raised when the configuration cannot safely run."""


settings = Settings()


# --------------------------------------------------------------------------------------
# Volume projection (plan §4.5: every session prints its projected volume; §4.8: grants
# carry a byte budget). Kept here so the server, the CLI and the client agree on the model.
# --------------------------------------------------------------------------------------

# Bytes per second per family for one mode, at default parameters.
_MODE_BYTES_PER_S: dict[str, float] = {
    # 40 header + 160 payload @ 50 Hz
    MODE_AUDIO: (HEADER_LEN + 160) * 50.0,
    # 1.5 Mbit/s application payload plus per-datagram header overhead at 30 fps / ~3 pkt frames
    MODE_VIDEO: 1_500_000 / 8 * 1.05,
    # 40 + 160 @ 1 Hz
    MODE_SOAK: (HEADER_LEN + 160) * 1.0,
    # HTTPS control samples: ~2 KB per second is generous
    MODE_CONTROL: 2048.0,
    # mapping reuses the audio stream (pauses only), no extra bytes
    MODE_MAPPING: 0.0,
    # capped by the session budget, modelled at half the in-tool ceiling. Uplink only: `load` is a
    # saturation probe, so it does not echo by default and must not be modelled as if it did.
    MODE_LOAD: 25_000_000 / 8,
    # 20 B frame + TLS record overhead @ 1 Hz
    MODE_WS: 200.0,
}

# Modes whose default is *not* to echo. Everything else doubles on the wire (server -> client).
_NO_ECHO_BY_DEFAULT: frozenset[str] = frozenset({MODE_LOAD})


def default_echo_policy(mode: str) -> str:
    return "none" if mode in _NO_ECHO_BY_DEFAULT else "all"


def mode_bytes_per_s(mode: str, families: int = 2, echo: bool | None = None) -> float:
    """Projected steady-state bytes per second for one mode.

    Echo roughly doubles the wire volume (server -> client). Both families are counted because every
    mode runs on v4 and v6 concurrently by default.
    """
    base = _MODE_BYTES_PER_S.get(mode, 0.0)
    if mode == MODE_MAPPING:
        return 0.0
    if echo is None:
        echo = mode not in _NO_ECHO_BY_DEFAULT
    factor = 2.0 if echo else 1.0
    return base * families * factor


def project_session_bytes(modes: list[str], duration_s: int, families: int = 2) -> int:
    """Total projected bytes for a requested mode set over a duration."""
    total = sum(mode_bytes_per_s(m, families) for m in modes)
    return int(total * duration_s)
