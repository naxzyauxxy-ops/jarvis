import pytest

from jarvis.security.auth import AuthError, AuthManager
from jarvis.security.permissions import Tier


def test_local_token(config):
    a = AuthManager(config)
    s = a.authenticate(a.local_token)
    assert s.is_local and s.max_tier == Tier.STANDARD
    with pytest.raises(AuthError):
        a.authenticate("nope")
    with pytest.raises(AuthError):
        a.authenticate(None)


def test_pairing_flow_and_revocation(config):
    a = AuthManager(config)
    code = a.start_pairing()["code"]
    res = a.complete_pairing(code, "Pixel")
    s = a.authenticate(res["token"])
    assert not s.is_local and s.name == "Pixel" and s.max_tier == Tier.STANDARD
    assert "token_hash" not in a.list_devices()[0]
    assert res["token"] not in config.path.read_text()  # only the hash is stored
    with pytest.raises(AuthError):  # single use
        a.complete_pairing(code, "Again")
    assert a.revoke_device(res["device_id"])
    with pytest.raises(AuthError):
        a.authenticate(res["token"])


def test_pairing_lockout(config):
    a = AuthManager(config)
    a.start_pairing()
    for _ in range(5):
        with pytest.raises(AuthError):
            a.complete_pairing("000000x", "x")
    with pytest.raises(AuthError) as e:
        a.complete_pairing(a.start_pairing()["code"], "x")
    assert e.value.status == 429


def test_remote_paused_blocks_devices_not_local(config):
    a = AuthManager(config)
    tok = a.complete_pairing(a.start_pairing()["code"], "Phone")["token"]
    config.set("remote.paused", True)
    with pytest.raises(AuthError) as e:
        a.authenticate(tok)
    assert e.value.status == 403
    assert a.authenticate(a.local_token).is_local


def test_device_tier_capped_by_local_ceiling(config):
    config.set("remote.max_tier", "elevated")
    a = AuthManager(config)
    tok = a.complete_pairing(a.start_pairing()["code"], "Phone")["token"]
    config.set("permissions.max_tier", "read_only")
    assert a.authenticate(tok).max_tier == Tier.READ_ONLY
