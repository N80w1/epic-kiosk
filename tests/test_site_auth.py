"""站点登录单元测试：密码校验、会话 Cookie 签名与校验、登录 gate。"""

import base64
import hashlib
import hmac as hmac_mod
import os
import time

import pytest


@pytest.fixture()
def main_module(tmp_path):
    os.environ.setdefault("INTERNAL_API_TOKEN", "ci-test-token")
    os.environ.setdefault("ENABLE_APSCHEDULER", "false")
    import fakeredis

    import main

    main.r = fakeredis.FakeRedis(decode_responses=True)
    main.INTERNAL_API_TOKEN = "test-signing-key"
    main.SITE_AUTH_ENABLED = True
    main.SITE_AUTH_USERNAME = "admin"
    pw_file = tmp_path / "site_auth_password"
    salt = os.urandom(16)
    derived = hashlib.pbkdf2_hmac("sha256", b"correct-horse", salt, 200000)
    pw_file.write_text(f"{salt.hex()}${derived.hex()}")
    main.SITE_AUTH_PASSWORD_FILE = str(pw_file)
    return main


def _signed_cookie(main_module, username="admin", expiry=None):
    expiry = int(time.time()) + 3600 if expiry is None else expiry
    payload = f"{username}.{expiry}"
    sig = hmac_mod.new(
        main_module.INTERNAL_API_TOKEN.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return base64.urlsafe_b64encode(f"{payload}.{sig}".encode()).decode()


def test_site_password_ok(main_module):
    assert main_module._site_auth_password_ok("correct-horse") is True


def test_site_password_wrong(main_module):
    assert main_module._site_auth_password_ok("wrong-horse") is False
    assert main_module._site_auth_password_ok("") is False


def test_site_password_malformed_file(main_module, tmp_path):
    bad = tmp_path / "bad_password"
    bad.write_text("not-a-salt-hash")
    main_module.SITE_AUTH_PASSWORD_FILE = str(bad)
    assert main_module._site_auth_password_ok("correct-horse") is False
    main_module.SITE_AUTH_PASSWORD_FILE = str(tmp_path / "missing")
    assert main_module._site_auth_password_ok("correct-horse") is False


def test_site_session_valid(main_module):
    cookie = _signed_cookie(main_module)
    assert main_module._site_verify_session(cookie) is True


def test_site_session_expired(main_module):
    cookie = _signed_cookie(main_module, expiry=int(time.time()) - 10)
    assert main_module._site_verify_session(cookie) is False


def test_site_session_tampered(main_module):
    cookie = _signed_cookie(main_module)
    tampered = ("A" if cookie[0] != "A" else "B") + cookie[1:]
    assert main_module._site_verify_session(tampered) is False
    assert main_module._site_verify_session("garbage") is False
    assert main_module._site_verify_session(None) is False


def test_site_session_wrong_user(main_module):
    cookie = _signed_cookie(main_module, username="mallory")
    assert main_module._site_verify_session(cookie) is False


def test_site_auth_gate(main_module):
    from fastapi.testclient import TestClient

    assert main_module._site_auth_active() is True
    client = TestClient(main_module.app, raise_server_exceptions=False)
    # 未登录：页面 302 到 /login，API 401，健康检查放行
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/login")
    response = client.get("/api/system_stats", follow_redirects=False)
    assert response.status_code == 401
    response = client.get("/health/ready", follow_redirects=False)
    assert response.status_code == 200
    # 错误密码：留在登录页并提示，无会话 Cookie
    response = client.post(
        "/login",
        data={"username": "admin", "password": "wrong-horse", "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "用户名或密码错误" in response.text
    assert "site_session" not in response.headers.get("set-cookie", "")
    # 正确密码：302 跳回首页并种下会话 Cookie，凭此 Cookie 可进站
    response = client.post(
        "/login",
        data={"username": "admin", "password": "correct-horse", "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert "site_session" in response.headers.get("set-cookie", "")
    cookie = response.headers["set-cookie"].split(";")[0].split("=", 1)[1]
    assert main_module._site_verify_session(cookie) is True
    response = client.get("/", cookies={"site_session": cookie}, follow_redirects=False)
    assert response.status_code == 200


def test_site_auth_disabled_passes_through(main_module):
    from fastapi.testclient import TestClient

    main_module.SITE_AUTH_ENABLED = False
    assert main_module._site_auth_active() is False
    client = TestClient(main_module.app, raise_server_exceptions=False)
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 200
