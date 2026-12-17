"""核心单元测试：凭据、令牌过期、日志脱敏、内部鉴权、直连模式、统计字段。"""
import json
import os

import pytest
from cryptography.fernet import Fernet

from app.secure_store import (
    CredentialCipher,
    account_for_token,
    confirm_pending_account_internal,
    connect,
    create_task_run,
    ensure_schema,
    get_account,
    hash_token,
    issue_account_token,
    update_task,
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


def _cipher():
    return CredentialCipher([Fernet.generate_key().decode()])


def test_manual_verify_task_creates_pending(tmp_path):
    db = _db(tmp_path)
    run_id, _token = create_task_run(
        db, _cipher(), "user@example.com", "manual_verify", password="pw-123456"
    )
    with connect(db) as conn:
        task = conn.execute(
            "SELECT mode, state FROM task_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        pending = conn.execute(
            "SELECT email FROM pending_credentials WHERE run_id=?", (run_id,)
        ).fetchone()
    assert task["mode"] == "manual_verify"
    assert task["state"] == "queued"
    assert pending["email"] == "user@example.com"


def test_confirm_pending_account_internal_success(tmp_path):
    db = _db(tmp_path)
    cipher = _cipher()
    run_id, _token = create_task_run(
        db, cipher, "user@example.com", "manual_verify", password="pw-123456"
    )
    update_task(db, run_id, state="succeeded")
    assert confirm_pending_account_internal(db, run_id) == "user@example.com"
    account = get_account(db, "user@example.com")
    assert account is not None
    assert cipher.decrypt(account["credential_ciphertext"]) == "pw-123456"
    with connect(db) as conn:
        pending = conn.execute(
            "SELECT 1 FROM pending_credentials WHERE run_id=?", (run_id,)
        ).fetchone()
    assert pending is None


def test_confirm_pending_account_internal_rejects_non_succeeded(tmp_path):
    db = _db(tmp_path)
    run_id, _token = create_task_run(
        db, _cipher(), "user@example.com", "manual_verify", password="pw-123456"
    )
    # queued 状态不得入库
    with pytest.raises(PermissionError):
        confirm_pending_account_internal(db, run_id)
    update_task(db, run_id, state="failed", error_type="manual_cancelled")
    with pytest.raises(PermissionError):
        confirm_pending_account_internal(db, run_id)
    assert get_account(db, "user@example.com") is None


def test_confirm_pending_account_internal_rejects_verify_mode(tmp_path):
    db = _db(tmp_path)
    run_id, _token = create_task_run(
        db, _cipher(), "user@example.com", "verify", password="pw-123456"
    )
    update_task(db, run_id, state="succeeded")
    with pytest.raises(PermissionError):
        confirm_pending_account_internal(db, run_id)


def test_old_schema_migrates_mode_check(tmp_path):
    # 模拟 v0.5.6 旧库：task_runs CHECK 不含 manual_verify，ensure_schema 应重建表
    import sqlite3

    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE task_runs (
            run_id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            mode TEXT NOT NULL CHECK(mode IN ('verify', 'claim')),
            state TEXT NOT NULL,
            access_token_hash TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 0,
            parent_run_id TEXT,
            retry_data TEXT NOT NULL DEFAULT '{}',
            error_type TEXT,
            status_message TEXT,
            hint TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(parent_run_id) REFERENCES task_runs(run_id)
        )
        """
    )
    conn.execute(
        "INSERT INTO task_runs (run_id, email, mode, state, access_token_hash,"
        " created_at, updated_at) VALUES ('r1', 'user@example.com', 'claim',"
        " 'failed', 'h', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    ensure_schema(db)
    run_id, _token = create_task_run(
        db, _cipher(), "user@example.com", "manual_verify", password="pw-123456"
    )
    with connect(db) as conn:
        rows = {
            row["run_id"]: row["mode"]
            for row in conn.execute("SELECT run_id, mode FROM task_runs")
        }
    assert rows["r1"] == "claim"
    assert rows[run_id] == "manual_verify"
