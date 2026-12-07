"""Phase 0 gate: configuration refuses unsafe combinations and volume projection is sane."""

from __future__ import annotations

import pytest

from config.settings import (
    MAX_PAYLOAD,
    MAX_PAYLOAD_ECHO,
    ConfigError,
    Settings,
    mode_bytes_per_s,
    project_session_bytes,
)


def _settings(**kw) -> Settings:
    base = dict(
        environment="development",
        hmac_secret="x" * 48,
        bootstrap_admin_sha256="a" * 64,
    )
    base.update(kw)
    return Settings(**base)


def test_dev_without_hmac_secret_warns_but_runs() -> None:
    s = _settings(hmac_secret="")
    warnings = s.validate_startup()
    assert any("ephemeral" in w for w in warnings)


def test_production_requires_hmac_secret() -> None:
    s = _settings(environment="production", hmac_secret="")
    with pytest.raises(ConfigError, match="CD_HMAC_SECRET"):
        s.validate_startup()


def test_production_requires_bootstrap_hash() -> None:
    s = _settings(environment="production", bootstrap_admin_sha256="")
    with pytest.raises(ConfigError, match="CD_BOOTSTRAP_ADMIN_SHA256"):
        s.validate_startup()


def test_admit_all_is_refused_on_a_public_bind() -> None:
    """Plan §4.8: CD_ADMIT_ALL is local-dev only; it must not be possible on a public pod."""
    s = _settings(admit_all=True, api_host="0.0.0.0")
    with pytest.raises(ConfigError, match="CD_ADMIT_ALL"):
        s.validate_startup()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_admit_all_is_allowed_on_loopback(host: str) -> None:
    s = _settings(admit_all=True, api_host=host)
    assert s.validate_startup() == []


def test_bootstrap_hash_must_be_sha256_hex() -> None:
    with pytest.raises(ValueError, match="64 lowercase hex"):
        Settings(bootstrap_admin_sha256="nothex")


def test_short_hmac_secret_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least 32"):
        Settings(hmac_secret="tooshort")


def test_udp_and_api_ports_must_differ() -> None:
    s = _settings(udp_port=8080, api_port=8080)
    with pytest.raises(ConfigError, match="must differ"):
        s.validate_startup()


def test_datagram_bounds_match_the_plan() -> None:
    assert MAX_PAYLOAD == 1160
    assert MAX_PAYLOAD_ECHO == 1136


def test_audio_projection_matches_the_brief_ballpark() -> None:
    # 200 B datagrams at 50 Hz, both families, with echo doubling the wire volume.
    per_s = mode_bytes_per_s("audio", families=2, echo=True)
    assert per_s == pytest.approx(200 * 50 * 2 * 2)
    # 60 s of diag (audio+control+ws) must be tens of MB, never GB.
    projected = project_session_bytes(["audio", "control", "ws"], 60)
    assert 1_000_000 < projected < 20_000_000


def test_mapping_and_disabled_modes_cost_nothing() -> None:
    assert mode_bytes_per_s("mapping") == 0.0
    assert project_session_bytes([], 3600) == 0


def test_soak_projection_fits_the_default_budget() -> None:
    """A 24 h soak is the point of T8; if the projection exceeds the budget it cannot run."""
    s = _settings()
    projected = project_session_bytes(["soak", "ws"], 24 * 3600)
    assert projected < s.session_byte_budget
