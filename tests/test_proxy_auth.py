"""外部 HTTP 代理账号密码：URL 编码、槽位加载、日志脱敏。"""


def test_proxy_url_encodes_special_chars_in_password():
    import worker

    slot = {
        "pool": "external",
        "host": "proxy.example.com",
        "port": 8080,
        "username": "user+1",
        "password": "p@ss:w?rd/&=#",
    }
    url = worker._proxy_url(slot)
    assert url == "http://user%2B1:p%40ss%3Aw%3Frd%2F%26%3D%23@proxy.example.com:8080"
    assert "p@ss" not in url


def test_proxy_url_without_auth_unchanged():
    import worker

    assert (
        worker._proxy_url({"host": "proxy.example.com", "port": 8080})
        == "http://proxy.example.com:8080"
    )
    assert (
        worker._proxy_url({"host": "h", "port": 3128, "username": "", "password": "x"})
        == "http://h:3128"
    )


def test_proxy_slots_load_with_auth(monkeypatch):
    import worker

    monkeypatch.setenv(
        "PROXY_POOLS_JSON",
        '[{"name":"external","host":"proxy.example.com","start_port":8080,"count":2,'
        '"username":"fake-user","password":"fake-pass"}]',
    )
    slots = worker._load_proxy_slots()
    assert len(slots) == 2
    assert slots[0]["username"] == "fake-user"
    assert slots[0]["password"] == "fake-pass"
    assert slots[1]["port"] == 8081


def test_proxy_slots_load_with_single_port(monkeypatch):
    import worker

    monkeypatch.setenv(
        "PROXY_POOLS_JSON",
        '[{"name":"external","host":"proxy.example.com","port":8080,'
        '"username":"fake-user","password":"fake-pass"}]',
    )
    slots = worker._load_proxy_slots()
    assert len(slots) == 1
    assert slots[0]["host"] == "proxy.example.com"
    assert slots[0]["port"] == 8080
    assert slots[0]["username"] == "fake-user"
    assert slots[0]["password"] == "fake-pass"


def test_redact_strips_proxy_credentials():
    import worker

    line = "using proxy http://fake-user:fake-pass@proxy.example.com:8080 for task"
    safe = worker.redact_log_line(line)
    assert "fake-user" not in safe
    assert "fake-pass" not in safe
    assert "http://***@proxy.example.com:8080" in safe
