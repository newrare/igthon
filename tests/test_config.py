"""Tests for src/core/config.py — IG credential selection by IG_ENV."""

import pytest
from pydantic import ValidationError

from src.core.config import Settings

_BOTH = {
    "ig_demo_api_key": "dk",
    "ig_demo_username": "du",
    "ig_demo_password": "dp",
    "ig_demo_account_id": "DACC",
    "ig_live_api_key": "lk",
    "ig_live_username": "lu",
    "ig_live_password": "lp",
    "ig_live_account_id": "LACC",
}


def _settings(**kwargs) -> Settings:
    # _env_file=None: never read the developer's real .env in tests.
    return Settings(_env_file=None, **kwargs)


def test_demo_selects_demo_credentials():
    s = _settings(ig_env="demo", **_BOTH)
    assert (s.ig_api_key, s.ig_username, s.ig_password, s.ig_account_id) == (
        "dk",
        "du",
        "dp",
        "DACC",
    )
    assert s.ig_base_url == "https://demo-api.ig.com/gateway/deal"


def test_live_selects_live_credentials():
    s = _settings(ig_env="live", **_BOTH)
    assert (s.ig_api_key, s.ig_username, s.ig_password, s.ig_account_id) == (
        "lk",
        "lu",
        "lp",
        "LACC",
    )
    assert s.ig_base_url == "https://api.ig.com/gateway/deal"


def test_live_with_empty_live_set_fails_and_names_the_variables():
    demo_only = {k: v for k, v in _BOTH.items() if not k.startswith("ig_live_")}
    with pytest.raises(ValidationError) as exc:
        _settings(ig_env="live", **demo_only)
    assert "IG_LIVE_API_KEY" in str(exc.value)
    assert "IG_LIVE_ACCOUNT_ID" in str(exc.value)


def test_unused_set_may_stay_empty():
    demo_only = {k: v for k, v in _BOTH.items() if not k.startswith("ig_live_")}
    assert _settings(ig_env="demo", **demo_only).ig_api_key == "dk"


def test_live_login_never_falls_back_to_the_demo_login():
    # Demo and live are separate IG logins: an empty live password must fail,
    # never reuse the demo one.
    partial = {**_BOTH, "ig_live_password": ""}
    with pytest.raises(ValidationError) as exc:
        _settings(ig_env="live", **partial)
    assert "IG_LIVE_PASSWORD" in str(exc.value)


def test_direct_credentials_bypass_the_selection():
    s = _settings(
        ig_env="demo",
        ig_api_key="k",
        ig_username="u",
        ig_password="p",
        ig_account_id="ACC",
    )
    assert s.ig_account_id == "ACC"
