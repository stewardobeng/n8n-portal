"""0.1.106: pick ANY registered sandbox server when attaching a workspace.

Steward, 2026-11-15: "Add the ability of the system to pick any of the servers when attaching to a
workspace, remember we will add other sandbox servers, so may it work even if new servers are added."

The registry (the sandbox admin portal) is the system of record for which sandbox servers exist and
holds their admin keys, so the n8n portal asks it to mint the tenant on the CHOSEN server and never
stores a sandbox admin key itself. A server added to the registry therefore appears here on the next
page load with no code change, which is what makes "even if new servers are added" true.

These tests pin:
  * the picked server's URL and search URL go into the workspace env block, NOT the portal's defaults
  * the chosen server id and name are recorded on the instance (so detach can find the tenant again)
  * an attach with no server chosen is REFUSED when the registry is configured
  * a failed inject deletes the tenant on the same server, so no orphan is left behind
  * detach deletes on the recorded server, never on another one
  * with no registry configured the original single-service path still runs
"""
import pytest

from app.config import settings
from app.services import ai_sandbox


STACK = '''services:
  n8n:
    image: n8nio/n8n:3.2.0
    environment:
      - N8N_RUNNERS_ENABLED=true
      - NODE_OPTIONS=--max-old-space-size=768
    volumes:
      - n8n_data:/home/node/.n8n
volumes:
  n8n_data:
'''


class FakeInstance(dict):
    def keys(self):
        return list(super().keys())


class FakePortainer:
    def __init__(self):
        self.content = STACK
        self.pushes = 0

    def get_stack(self, stack_id):
        return {"Env": [{"name": "N8N_ENCRYPTION_KEY", "value": "x"}]}

    def get_stack_file(self, stack_id):
        return self.content

    def update_stack_file(self, stack_id, env_id, content, env_vars):
        self.content = content
        self.pushes += 1


@pytest.fixture()
def pc(monkeypatch):
    fake = FakePortainer()
    monkeypatch.setattr(ai_sandbox, "PortainerClient", lambda: fake)
    monkeypatch.setattr(settings, "sandbox_admin_url", "https://sandbox-admin.steprotech.com")
    monkeypatch.setattr(settings, "sandbox_admin_api_token", "machine-token")
    return fake


@pytest.fixture()
def registry(monkeypatch):
    """A fake registry that records every call, so the test can assert WHERE it went."""
    calls = []
    servers = [
        {"id": 1, "name": "sandbox-oci-1", "service_url": "https://sandbox.steprotech.com",
         "search_url": "https://sandbox-search.steprotech.com", "region": "us", "last_check_ok": 1},
        {"id": 2, "name": "sandbox-oci-2", "service_url": "https://sandbox2.steprotech.com",
         "search_url": "https://sandbox2-search.steprotech.com", "region": "ca", "last_check_ok": 1},
    ]

    def fake_registry(method, path, body=None, timeout=60.0):
        calls.append((method, path, body))
        if method == "GET" and path == "/api/v1/servers":
            return 200, {"data": servers}
        if method == "POST" and path == "/api/v1/tenants":
            sid = int(body["server_id"])
            chosen = next(s for s in servers if s["id"] == sid)
            return 200, {"tenant_id": "tenant-%d" % sid, "api_key": "key-%d" % sid,
                         "service_url": chosen["service_url"], "search_url": chosen["search_url"],
                         "server_id": sid, "server_name": chosen["name"]}
        return 200, {}

    monkeypatch.setattr(ai_sandbox, "_registry", fake_registry)
    return calls


def _inst(**kw):
    base = {"id": 24, "stack_name": "steward", "environment_id": 8, "stack_id": 94,
            "managed": 1, "ai_sandbox": 0, "ai_sandbox_tenant_id": "",
            "ai_sandbox_server_id": 0, "ai_sandbox_server_name": ""}
    base.update(kw)
    return FakeInstance(base)


def _capture_db(monkeypatch):
    calls = []
    monkeypatch.setattr(ai_sandbox.db, "update_instance", lambda iid, **kw: calls.append((iid, kw)))
    monkeypatch.setattr(ai_sandbox.db, "_row_get",
                        lambda row, key, default=None: row.get(key, default))
    return calls


def test_the_server_list_comes_from_the_registry(pc, registry):
    out = ai_sandbox.list_servers()
    assert out["registry"]["configured"] is True
    assert [s["name"] for s in out["servers"]] == ["sandbox-oci-1", "sandbox-oci-2"]
    assert registry[0][:2] == ("GET", "/api/v1/servers")


def test_without_a_registry_the_legacy_single_service_is_offered(pc, monkeypatch):
    monkeypatch.setattr(settings, "sandbox_admin_url", "")
    monkeypatch.setattr(settings, "sandbox_admin_api_token", "")
    monkeypatch.setattr(settings, "ai_sandbox_url", "https://sandbox.steprotech.com")
    monkeypatch.setattr(settings, "ai_sandbox_admin_key", "legacy-admin")
    out = ai_sandbox.list_servers()
    assert out["registry"]["configured"] is False
    assert out["servers"][0]["service_url"] == "https://sandbox.steprotech.com"


def test_attach_uses_the_chosen_server_urls(pc, registry, monkeypatch):
    calls = _capture_db(monkeypatch)
    result = ai_sandbox.attach(_inst(), server_id=2)
    assert result["server_id"] == 2 and result["server_name"] == "sandbox-oci-2"
    assert result["sandbox_url"] == "https://sandbox2.steprotech.com"
    assert "- N8N_SANDBOX_SERVICE_URL=https://sandbox2.steprotech.com" in pc.content
    assert "- N8N_INSTANCE_AI_SEARXNG_URL=https://sandbox2-search.steprotech.com" in pc.content
    assert "- N8N_SANDBOX_SERVICE_API_KEY=key-2" in pc.content
    assert "steprotech.com/search" not in pc.content   # no confusion with server 1's names
    assert calls[-1][1]["ai_sandbox"] == 1
    assert calls[-1][1]["ai_sandbox_server_id"] == 2
    assert calls[-1][1]["ai_sandbox_server_name"] == "sandbox-oci-2"


def test_attach_refuses_to_guess_a_server(pc, registry, monkeypatch):
    _capture_db(monkeypatch)
    with pytest.raises(ValueError) as exc:
        ai_sandbox.attach(_inst())
    assert "choose a sandbox server" in str(exc.value)
    # nothing was minted and nothing was redeployed
    assert not [c for c in registry if c[0] == "POST"]
    assert pc.pushes == 0


def test_a_failed_inject_deletes_the_tenant_on_the_same_server(pc, registry, monkeypatch):
    _capture_db(monkeypatch)
    pc.content = STACK + ai_sandbox.MARK_START + "\n"    # already carries a block -> inject refuses
    with pytest.raises(ValueError):
        ai_sandbox.attach(_inst(), server_id=2)
    deletes = [c for c in registry if c[0] == "DELETE"]
    assert deletes and deletes[-1][1] == "/api/v1/tenants/2/tenant-2", deletes


def test_detach_deletes_on_the_recorded_server(pc, registry, monkeypatch):
    calls = _capture_db(monkeypatch)
    attached = _inst(ai_sandbox=1, ai_sandbox_tenant_id="tenant-2",
                     ai_sandbox_server_id=2, ai_sandbox_server_name="sandbox-oci-2")
    # give the file the block it is supposed to remove
    pc.content = ai_sandbox._inject(STACK, "key-2", "https://sandbox2.steprotech.com",
                                    "https://sandbox2-search.steprotech.com")
    result = ai_sandbox.detach(attached)
    assert result["attached"] is False
    deletes = [c for c in registry if c[0] == "DELETE"]
    assert deletes[-1][1] == "/api/v1/tenants/2/tenant-2"
    assert calls[-1][1]["ai_sandbox_server_id"] == 0
    assert ai_sandbox.MARK_START not in pc.content


def test_a_new_server_needs_no_code_change(pc, monkeypatch):
    """A third server added to the registry is offered and usable immediately."""
    servers = [{"id": 3, "name": "sandbox-oci-3", "service_url": "https://sandbox3.steprotech.com",
                "search_url": "https://sandbox3-search.steprotech.com", "region": "eu",
                "last_check_ok": None}]

    def fake_registry(method, path, body=None, timeout=60.0):
        if method == "GET":
            return 200, {"data": servers}
        chosen = next(s for s in servers if s["id"] == int(body["server_id"]))
        return 200, {"tenant_id": "t3", "api_key": "k3", "service_url": chosen["service_url"],
                     "search_url": chosen["search_url"], "server_name": chosen["name"]}

    monkeypatch.setattr(ai_sandbox, "_registry", fake_registry)
    _capture_db(monkeypatch)
    out = ai_sandbox.list_servers()
    assert out["servers"][0]["name"] == "sandbox-oci-3"
    result = ai_sandbox.attach(_inst(), server_id=3)
    assert result["sandbox_url"] == "https://sandbox3.steprotech.com"
    assert "sandbox3-search.steprotech.com" in pc.content


def test_a_failed_redeploy_deletes_the_tenant_it_just_minted(pc, registry, monkeypatch):
    """Portainer answering 409 mid-attach used to leave an orphan tenant nobody could revoke.

    Observed live on 2026-11-15: the detach's recreate was still running, the attach's PUT answered
    "Stack deployment is already in progress", and the tenant minted a moment earlier stayed on the
    server. The fix drops it on that same server so a failed attach leaves nothing behind.
    """
    _capture_db(monkeypatch)

    def boom(stack_id, env_id, content, env_vars):
        raise RuntimeError("Portainer PUT /stacks/94 -> 409: Stack deployment is already in progress")

    monkeypatch.setattr(pc, "update_stack_file", boom)
    with pytest.raises(RuntimeError):
        ai_sandbox.attach(_inst(), server_id=2)
    deletes = [c for c in registry if c[0] == "DELETE"]
    assert deletes and deletes[-1][1] == "/api/v1/tenants/2/tenant-2"
