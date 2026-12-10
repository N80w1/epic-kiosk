"""核心单元测试：凭据、令牌过期、日志脱敏、内部鉴权、直连模式、统计字段。"""
import json
import os

import pytest
from cryptography.fernet import Fernet

from app.secure_store import (
    CredentialCipher,
    account_for_token,
    connect,
    ensure_schema,
    hash_token,
    issue_account_token,
)


def _db(tmp_path):
    path = str(tmp_path / "kiosk.db")
    ensure_schema(path)
    return path


def test_fernet_roundtrip_and_token_hash():
    cipher = CredentialCipher([Fernet.generate_key().decode()])
    assert cipher.decrypt(cipher.encrypt("s3cret-password")) == "s3cret-password"
    assert hash_token("abc") != "abc"
    assert len(hash_token("abc")) == 64


def test_account_token_expiry(tmp_path):
    db = _db(tmp_path)
    with connect(db) as conn:
        conn.execute(
            "INSERT INTO accounts (email, credential_ciphertext) VALUES (?, ?)",
            ("user@example.com", "ciphertext"),
        )
    token = issue_account_token(db, "user@example.com")
    assert account_for_token(db, token)["email"] == "user@example.com"
    # 过期后失效
    with connect(db) as conn:
        conn.execute(
            "UPDATE accounts SET access_token_expires_at='2000-01-01T00:00:00+00:00'"
        )
    assert account_for_token(db, token) is None
    # 旧令牌无过期时间视为已过期
    with connect(db) as conn:
        conn.execute("UPDATE accounts SET access_token_expires_at=NULL")
    assert account_for_token(db, token) is None


def test_indexes_exist(tmp_path):
    db = _db(tmp_path)
    with connect(db) as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
    assert {"idx_logs_email", "idx_task_runs_state"} <= names


def test_redact_log_line():
    import worker

    line = worker.redact_log_line(
        "login user@example.com password=hunter2 token=abcdef",
        email="user@example.com",
        password="hunter2",
    )
    assert "user@example.com" not in line
    assert "hunter2" not in line
    assert "abcdef" not in line


def test_direct_mode_and_local_cover():
    import worker

    assert worker.PROXY_MODE == "direct"
    ready, _idx = worker.ensure_warp_ready(0)
    assert ready is True
    assert worker.get_warp_proxy_url(0) == ""
    assert worker.scrape_and_download_image("Some Game") is None


@pytest.fixture()
def main_module():
    os.environ.setdefault("INTERNAL_API_TOKEN", "ci-test-token")
    os.environ.setdefault("ENABLE_APSCHEDULER", "false")
    import fakeredis

    import main

    main.r = fakeredis.FakeRedis(decode_responses=True)
    return main


def test_internal_token_required(main_module):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        main_module.get_active_task_logs(authorization=None)
    assert exc.value.status_code == 401
    result = main_module.get_active_task_logs(
        authorization=f"Bearer {main_module.INTERNAL_API_TOKEN}"
    )
    assert result["active"] is False


def test_system_stats_aggregate_only(main_module):
    stats = main_module.get_system_stats()
    assert set(stats) == {
        "total_accounts",
        "verified_accounts",
        "pending_accounts",
        "today_claims",
        "total_claims",
        "queue_length",
        "processing_count",
    }


def test_manual_login_status_hides_email(main_module):
    session = "a" * 32
    main_module.r.setex(f"manual_login:owner:{session}", 60, "user@example.com")
    main_module.r.setex(
        f"manual_login:status:{session}",
        60,
        json.dumps({"status": "ready", "msg": "ok", "email": "user@example.com"}),
    )
    payload = main_module.manual_login_status(session)
    assert "email" not in payload
    assert payload["status"] == "ready"
