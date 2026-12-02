import time

import pytest
from fastapi.testclient import TestClient

import app.main as m


class FakeResult:
    def __init__(self, status_code=200, rows=None):
        self.status_code = status_code
        self._rows = rows if rows is not None else []
        self.text = "[]"

    def json(self):
        return self._rows


class FakeSupabase:
    """Minimal stand-in for the PostgREST endpoint of the agentflow_secrets table."""

    def __init__(self):
        self.rows = []
        self.select_status = 200
        self.patch_status = 200
        self.post_status = 201
        self.lose_response = False

    def select(self):
        if self.select_status >= 300:
            return FakeResult(self.select_status, [])
        return FakeResult(200, sorted(self.rows, key=lambda r: r.get("updated_at") or "", reverse=True))

    def select_one(self, params):
        raw = (params or {}).get("name", "")
        target = raw[3:] if raw.startswith("eq.") else raw
        return FakeResult(200, [dict(r) for r in self.rows if r["name"] == target])

    def update(self, params, body):
        if self.patch_status >= 300:
            return FakeResult(self.patch_status, [])
        raw = (params or {}).get("name", "")
        target = raw[3:] if raw.startswith("eq.") else raw
        hits = [r for r in self.rows if r["name"] == target]
        for row in hits:
            row.update(body)
        if self.lose_response and hits:
            raise RuntimeError("simulated read timeout after the write applied")
        return FakeResult(200, hits)

    def insert(self, body):
        if self.post_status >= 300:
            return FakeResult(self.post_status, [])
        self.rows.append(dict(body))
        if self.lose_response:
            raise RuntimeError("simulated read timeout after the write applied")
        return FakeResult(201, [dict(body)])


def use_disk(path):
    """Point the module at a fresh empty cache file, as a restarted instance has."""
    m.DB = str(path)
    m._hydrated = False
    m._hydrate_last_attempt = 0.0


def install(monkeypatch, fake, tmp_path):
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-key")
    monkeypatch.setattr(m.httpx, "get", lambda *a, **k: fake.select())

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def patch(self, url, params=None, headers=None, json=None):
            assert url == "https://project.supabase.co/rest/v1/agentflow_secrets"
            return fake.update(params, json)

        async def post(self, url, headers=None, json=None):
            assert url == "https://project.supabase.co/rest/v1/agentflow_secrets"
            return fake.insert(json)

        async def get(self, url, params=None, headers=None):
            assert url == "https://project.supabase.co/rest/v1/agentflow_secrets"
            return fake.select_one(params)

    monkeypatch.setattr(m.httpx, "AsyncClient", Client)
    use_disk(tmp_path / "vault.sqlite3")
    return fake


@pytest.fixture
def remote(monkeypatch, tmp_path):
    return install(monkeypatch, FakeSupabase(), tmp_path)


def test_saved_key_survives_restart(remote, tmp_path):
    client = TestClient(m.app)
    saved = client.post(
        "/platform/secrets",
        json={"name": "STRIPE_SECRET_KEY", "value": "sk_live_1234567890ABCDEF"},
    ).json()
    assert saved["ok"] is True
    assert saved["durable"] is True
    assert len(remote.rows) == 1
    assert remote.rows[0]["name"] == "STRIPE_SECRET_KEY"
    assert "sk_live_1234567890ABCDEF" not in remote.rows[0]["value_encrypted"]

    # The container restarts: the cache file is gone and no memory survives.
    restarted = tmp_path / "after_restart.sqlite3"
    use_disk(restarted)
    assert not restarted.exists()

    listed = client.get("/platform/secrets").json()
    assert listed["durable_store"] is True
    stored = {row["name"]: row for row in listed["secrets"]}
    assert "STRIPE_SECRET_KEY" in stored
    assert stored["STRIPE_SECRET_KEY"]["masked"] == "sk_liv...CDEF"
    assert stored["STRIPE_SECRET_KEY"]["updated_at"] != "render_env_fallback"
    assert client.get("/platform/diagnostics").json()["stripe"] is True


def test_save_warns_when_no_durable_store(monkeypatch, tmp_path):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.setattr(m.httpx, "get", lambda *a, **k: pytest.fail("no store configured, no hydration call expected"))
    use_disk(tmp_path / "vault.sqlite3")

    client = TestClient(m.app)
    body = client.post("/platform/secrets", json={"name": "GROQ_API_KEY", "value": "gsk_abcdef1234567890"}).json()
    assert body["ok"] is True
    assert body["durable"] is False
    assert "lost on the next restart" in body["warning"]
    assert client.get("/platform/secrets").json()["durable_store"] is False


def test_failed_durable_write_is_loud_and_not_cached(remote):
    remote.patch_status = 500
    remote.post_status = 500
    client = TestClient(m.app)

    body = client.post(
        "/platform/secrets",
        json={"name": "OPENAI_API_KEY", "value": "sk-proj-abcdef1234567890"},
    ).json()
    assert body["ok"] is False
    assert body["durable"] is False
    assert "durable store write failed" in body["error"]

    # A rejected save must not leave a value that live calls would read.
    assert m.vault_secret("OPENAI_API_KEY") is None
    assert client.get("/platform/diagnostics").json()["openai"] is False


def test_lost_write_response_is_confirmed_by_read_back(remote):
    remote.lose_response = True

    body = TestClient(m.app).post(
        "/platform/secrets",
        json={"name": "OPENAI_API_KEY", "value": "sk-proj-abcdef1234567890"},
    ).json()
    assert body["ok"] is True
    assert body["durable"] is True
    assert m.vault_secret("OPENAI_API_KEY") == "sk-proj-abcdef1234567890"


def test_stale_hydration_row_does_not_overwrite_a_newer_save(remote):
    client = TestClient(m.app)
    client.post("/platform/secrets", json={"name": "STRIPE_SECRET_KEY", "value": "sk_live_1234567890NEWKEY"})

    # A load that started before the save finishes late and carries the older row.
    m.cache_secret("STRIPE_SECRET_KEY", m.enc("sk_live_1234567890OLDKEY"), "sk_liv...OLD", "2000-01-01T00:00:00")
    assert m.vault_secret("STRIPE_SECRET_KEY") == "sk_live_1234567890NEWKEY"

    # A newer row still replaces the cached value.
    m.cache_secret("STRIPE_SECRET_KEY", m.enc("sk_live_1234567890NEWER1"), "sk_liv...NEW", "2999-01-01T00:00:00")
    assert m.vault_secret("STRIPE_SECRET_KEY") == "sk_live_1234567890NEWER1"


def test_failed_hydration_is_retried_after_the_interval(remote):
    remote.select_status = 500
    remote.rows = [{"name": "OPENAI_API_KEY", "value_encrypted": m.enc("sk-proj-abcdef1234567890"),
                    "masked_value": "sk-pro...7890", "updated_at": "2026-12-01T00:00:00"}]

    # Boot loading fails; the retry gate keeps the next call from refetching.
    assert m.hydrate_cache() is False
    m._hydrate_last_attempt = time.monotonic()
    assert m.vault_secret("OPENAI_API_KEY") is None

    # The store recovers and the retry window passes: the key loads without a restart.
    remote.select_status = 200
    m._hydrate_last_attempt = 0.0
    assert m.vault_secret("OPENAI_API_KEY") == "sk-proj-abcdef1234567890"


def test_unknown_key_is_rejected(remote):
    body = TestClient(m.app).post("/platform/secrets", json={"name": "NOT_A_KEY", "value": "abc123456789"}).json()
    assert body["ok"] is False
    assert remote.rows == []
