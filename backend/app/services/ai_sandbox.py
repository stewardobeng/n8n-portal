"""Attach or detach the shared n8n AI sandbox (n8n-sandbox provider) for ONE workspace.

Mirrors `python_runner`: an admin turns the feature on for a workspace, this module writes a marked
block of environment variables into that workspace's live stack file and Portainer redeploys it against
the same volume, so workflows, executions and credentials survive.

What n8n needs for a self-hosted (non-Daytona) sandbox:
    N8N_INSTANCE_AI_SANDBOX_ENABLED=true
    N8N_INSTANCE_AI_SANDBOX_PROVIDER=n8n-sandbox
    N8N_SANDBOX_SERVICE_URL=<sandbox-api base url>
    N8N_SANDBOX_SERVICE_API_KEY=<a tenant key from that service>
plus, for the bundled web search:
    N8N_INSTANCE_AI_SEARXNG_URL=<searxng base url>

Sandbox SERVERS are a fleet, not one box (0.1.106, Steward 2026-11-15: "pick any of the servers when
attaching to a workspace ... even if new servers are added"). When the sandbox admin portal is configured
(`SANDBOX_ADMIN_URL` + `SANDBOX_ADMIN_API_TOKEN`), an attach PICKS a registered server: this module asks
that portal to mint the tenant on the chosen server and gets back its service URL, search URL and key.
This portal therefore never stores a sandbox admin key, and a server added to the registry shows up here
on the next page load with no code change. Without the registry configured it falls back to the original
single-service behaviour through `AI_SANDBOX_URL`.

Each workspace gets its OWN tenant key, so revoking one workspace cannot affect another. Nothing here touches the model key: Steward's decision (2026-11-12)
is that each user supplies their own model in their instance. `settings.ai_sandbox_model_api_key` exists
so a fleet-wide model can be injected later without changing the shape of this module.

The marker comment makes detachment exact: it cuts the block it inserted and nothing else.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from .. import db
from ..config import settings
from .portainer_client import PortainerClient

MARK_START = "# >>> ai-sandbox:env-start"
MARK_END = "# >>> ai-sandbox:env-end"
INDENT = "      "  # matches the template's sequence items inside the n8n service environment


class SandboxError(RuntimeError):
    """The shared sandbox service refused or was unreachable."""


def _api(method: str, path: str, body=None, timeout: float = 60.0):
    url = settings.ai_sandbox_url.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-Api-Key", settings.ai_sandbox_admin_key)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode()) if raw else {})
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode(errors="replace")
        raise SandboxError(f"sandbox service returned {exc.code}: {detail}") from exc
    except Exception as exc:  # noqa: BLE001
        raise SandboxError(f"sandbox service unreachable: {type(exc).__name__}") from exc


def registry_configured() -> bool:
    """True when the sandbox admin portal is wired in (then a server MUST be chosen)."""
    return bool(settings.sandbox_admin_url and settings.sandbox_admin_api_token)


def _registry(method: str, path: str, body=None, timeout: float = 60.0):
    """Call the sandbox admin portal's MACHINE api (list servers, mint/delete a tenant)."""
    url = settings.sandbox_admin_url.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + settings.sandbox_admin_api_token)
    req.add_header("Accept", "application/json")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw.decode()) if raw else {})
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode(errors="replace")
        raise SandboxError(f"sandbox registry returned {exc.code}: {detail}") from exc
    except Exception as exc:  # noqa: BLE001
        raise SandboxError(f"sandbox registry unreachable: {type(exc).__name__}") from exc


def list_servers() -> dict:
    """Servers a workspace can be attached to. Read live, never cached: the registry is the
    system of record, so a server added there is offered here immediately."""
    if not registry_configured():
        legacy = bool(settings.ai_sandbox_url and settings.ai_sandbox_admin_key)
        return {
            "registry": {"configured": False, "url": ""},
            "servers": ([{"id": 0, "name": "default (legacy single service)",
                          "service_url": settings.ai_sandbox_url,
                          "search_url": settings.ai_sandbox_search_url,
                          "region": "", "last_check_ok": None}] if legacy else []),
        }
    status, body = _registry("GET", "/api/v1/servers", timeout=20.0)
    if status != 200:
        raise SandboxError(f"sandbox registry answered {status}")
    servers = (body or {}).get("data") or []
    return {"registry": {"configured": True, "url": settings.sandbox_admin_url},
            "servers": servers}


def service_health() -> dict:
    """Read-only health of the shared sandbox service (used by the admin UI before an attach)."""
    if not settings.ai_sandbox_url or not settings.ai_sandbox_admin_key:
        return {"configured": False, "reachable": False, "reason": "no sandbox service configured"}
    try:
        status, body = _api("GET", "/healthz", timeout=15.0)
        return {"configured": True, "reachable": status == 200,
                "url": settings.ai_sandbox_url, "response": body}
    except SandboxError as exc:
        return {"configured": True, "reachable": False, "url": settings.ai_sandbox_url, "reason": str(exc)}


def _mint_tenant(instance) -> tuple[str, str]:
    """Create a tenant for this workspace and return (tenant_id, api_key).

    The key is a secret: it goes into the stack file and is never returned to the caller or logged.
    """
    name = str(instance["stack_name"])[:60]
    external_ref = "instance-%d" % int(instance["id"])
    status, body = _api("POST", "/admin/tenants",
                        {"name": name, "external_ref": external_ref})
    if status not in (200, 201):
        raise SandboxError(f"could not create a sandbox tenant (HTTP {status})")
    tenant = (body or {}).get("tenant") or {}
    key = (body or {}).get("key") or {}
    if not tenant.get("id") or not key.get("api_key"):
        raise SandboxError("sandbox service did not return a tenant key")
    return str(tenant["id"]), str(key["api_key"])


def _mint_via_registry(instance, server_id: int) -> dict:
    """Mint a tenant on the CHOSEN registered server (0.1.106).

    The sandbox admin portal holds the admin keys, so this portal asks it and receives the three
    values the workspace needs. Nothing here knows a sandbox admin key.
    """
    if not server_id:
        raise ValueError(
            "choose a sandbox server: the portal has a registry of servers, so an attach must say "
            "which one this workspace should use")
    name = str(instance["stack_name"])[:60]
    status, body = _registry("POST", "/api/v1/tenants",
                             {"server_id": int(server_id), "name": name})
    if status != 200:
        raise SandboxError(f"could not create a sandbox tenant on server {server_id} (HTTP {status})")
    body = body or {}
    if not body.get("tenant_id") or not body.get("api_key"):
        raise SandboxError("the sandbox registry did not return a tenant key")
    if not body.get("service_url"):
        raise SandboxError("the sandbox registry did not return the server's service URL")
    return {
        "tenant_id": str(body["tenant_id"]),
        "tenant_key": str(body["api_key"]),
        "service_url": str(body["service_url"]),
        "search_url": str(body.get("search_url") or ""),
        "server_id": int(server_id),
        "server_name": str(body.get("server_name") or ""),
    }


def _drop_tenant_on_server(server_id: int, tenant_id: str) -> None:
    """Delete a tenant through the registry (which knows that server's admin key)."""
    if not (server_id and tenant_id):
        return
    try:
        _registry("DELETE", "/api/v1/tenants/%d/%s" % (int(server_id), tenant_id), timeout=30.0)
    except SandboxError:
        pass


def _drop_tenant(tenant_id: str) -> None:
    """Best effort: a tenant with sandboxes still attached refuses deletion, which is fine."""
    if not tenant_id:
        return
    try:
        _api("DELETE", "/admin/tenants/%s" % tenant_id, timeout=30.0)
    except SandboxError:
        pass


def _env_lines(tenant_key: str, service_url: str = "", search_url: str = "") -> str:
    """The marked block. `service_url`/`search_url` name the CHOSEN server; empty means the
    portal's own single-service settings (legacy path)."""
    service_url = (service_url or settings.ai_sandbox_url).rstrip("/")
    search_url = (search_url or settings.ai_sandbox_search_url).rstrip("/")
    lines = [
        MARK_START,
        f"{INDENT}- N8N_INSTANCE_AI_SANDBOX_ENABLED=true",
        f"{INDENT}- N8N_INSTANCE_AI_SANDBOX_PROVIDER=n8n-sandbox",
        f"{INDENT}- N8N_SANDBOX_SERVICE_URL={service_url}",
        f"{INDENT}- N8N_SANDBOX_SERVICE_API_KEY={tenant_key}",
    ]
    if search_url:
        lines.append(f"{INDENT}- N8N_INSTANCE_AI_SEARXNG_URL={search_url}")
    # Room for a fleet-wide model later: only injected when the portal is actually configured with one.
    if settings.ai_sandbox_model_api_key:
        if settings.ai_sandbox_model:
            lines.append(f"{INDENT}- N8N_INSTANCE_AI_MODEL={settings.ai_sandbox_model}")
        if settings.ai_sandbox_model_url:
            lines.append(f"{INDENT}- N8N_INSTANCE_AI_MODEL_URL={settings.ai_sandbox_model_url.rstrip('/')}")
        lines.append(f"{INDENT}- N8N_INSTANCE_AI_MODEL_API_KEY={settings.ai_sandbox_model_api_key}")
    lines.append(MARK_END)
    return "\n".join(lines)


def _inject(content: str, tenant_key: str, service_url: str = "", search_url: str = "") -> str:
    """Put the marked block inside the n8n service's environment list."""
    if MARK_START in content:
        raise ValueError("this workspace already carries an ai-sandbox block")
    block = _env_lines(tenant_key, service_url, search_url)

    anchor = f"{INDENT}- N8N_RUNNERS_ENABLED=true"
    if content.count(anchor) == 1:
        return content.replace(anchor, anchor + "\n" + block, 1)

    env_head = re.search(r"^    environment:\s*$", content, flags=re.M)
    if env_head:
        at = env_head.end()
        return content[:at] + "\n" + block + content[at:]

    raise ValueError(
        "could not find the n8n service environment block in this stack file, so the AI sandbox "
        "was not attached (stack file unchanged)")


def _strip(content: str) -> str:
    """Remove exactly the block this module inserted."""
    start = content.find(MARK_START)
    if start < 0:
        raise ValueError("this workspace has no ai-sandbox block to remove")
    end = content.find(MARK_END, start)
    if end < 0:
        raise ValueError("the ai-sandbox block is malformed (no end marker); fix the stack file by hand")
    end += len(MARK_END)
    # Eat ONLY the newline the injector added in front of the block. The newline AFTER the end marker
    # belongs to the original file, so consuming it would shorten the file by one line and detach
    # would not be byte-exact (pinned by test_detach_restores_the_file_exactly).
    if content[start - 1:start] == "\n":
        start -= 1
    return content[:start] + content[end:]


def _guard(instance, want_attached: bool) -> tuple[int, int, str, list]:
    attached = bool(db._row_get(instance, "ai_sandbox", 0))
    if want_attached and attached:
        raise ValueError("the AI sandbox is already attached to this workspace")
    if not want_attached and not attached:
        raise ValueError("the AI sandbox is not attached to this workspace")
    if not db._row_get(instance, "managed", 1):
        raise ValueError(
            "this is an attached (externally managed) workspace; the portal does not own its compose "
            "file, so the AI sandbox cannot be changed here")
    stack_id = instance["stack_id"] if "stack_id" in instance.keys() else None
    if not stack_id or int(stack_id) <= 0:
        raise ValueError("this workspace has no Portainer stack record, so the AI sandbox cannot be changed")
    pc = PortainerClient()
    env_id = int(instance["environment_id"])
    stack_id = int(stack_id)
    detail = pc.get_stack(stack_id) or {}
    env_vars = list(detail.get("Env") or [])
    return stack_id, env_id, pc.get_stack_file(stack_id), env_vars


def attach(instance, server_id: int = 0) -> dict:
    """Attach a sandbox to one workspace. Returns a summary WITHOUT the key.

    With the server registry configured, `server_id` picks WHICH sandbox server this workspace uses
    (0.1.106). Without it the original single-service path runs, exactly as before.
    """
    if registry_configured():
        # the registry is authoritative for which servers exist; a bad id or a dead server fails here
        picked = _mint_via_registry(instance, server_id)
    else:
        if not settings.ai_sandbox_url or not settings.ai_sandbox_admin_key:
            raise ValueError("the portal has no sandbox service configured (AI_SANDBOX_URL / _ADMIN_KEY)")
        health = service_health()
        if not health.get("reachable"):
            raise SandboxError("the shared sandbox service is not reachable: %s"
                               % health.get("reason", "no response"))
        tenant_id, tenant_key = _mint_tenant(instance)
        picked = {"tenant_id": tenant_id, "tenant_key": tenant_key,
                  "service_url": settings.ai_sandbox_url,
                  "search_url": settings.ai_sandbox_search_url,
                  "server_id": 0, "server_name": ""}

    stack_id, env_id, content, env_vars = _guard(instance, want_attached=True)
    try:
        new_content = _inject(content, picked["tenant_key"], picked["service_url"], picked["search_url"])
    except ValueError:
        if picked["server_id"]:
            _drop_tenant_on_server(picked["server_id"], picked["tenant_id"])
        else:
            _drop_tenant(picked["tenant_id"])
        raise

    pc = PortainerClient()
    try:
        pc.update_stack_file(stack_id, env_id, new_content, env_vars)
    except Exception:
        # The redeploy failed (Portainer 409 "deployment already in progress" is the common one),
        # so the tenant we just minted would be an orphan nobody can attach or revoke. Drop it on
        # the server it was created on, then let the caller see the real error.
        if picked["server_id"]:
            _drop_tenant_on_server(picked["server_id"], picked["tenant_id"])
        else:
            _drop_tenant(picked["tenant_id"])
        raise
    db.update_instance(instance["id"], ai_sandbox=1,
                       ai_sandbox_tenant_id=picked["tenant_id"],
                       ai_sandbox_server_id=picked["server_id"],
                       ai_sandbox_server_name=picked["server_name"])
    return {
        "instance_id": instance["id"],
        "attached": True,
        "sandbox_url": picked["service_url"],
        "search_url": picked["search_url"],
        "tenant_id": picked["tenant_id"],
        "server_id": picked["server_id"],
        "server_name": picked["server_name"],
        "note": ("Stack redeployed against the same volume, so workflows and credentials were preserved. "
                 "The user still needs to choose a model in their instance's Assistant settings."),
    }


def detach(instance) -> dict:
    """Remove the sandbox from one workspace and revoke its tenant key.

    The tenant is deleted on the server it was minted on (recorded per workspace), so a detach never
    reaches into another server.
    """
    stack_id, env_id, content, env_vars = _guard(instance, want_attached=False)
    tenant_id = db._row_get(instance, "ai_sandbox_tenant_id", "") or ""
    server_id = int(db._row_get(instance, "ai_sandbox_server_id", 0) or 0)
    new_content = _strip(content)
    pc = PortainerClient()
    pc.update_stack_file(stack_id, env_id, new_content, env_vars)
    if server_id:
        _drop_tenant_on_server(server_id, tenant_id)
    else:
        _drop_tenant(tenant_id)
    db.update_instance(instance["id"], ai_sandbox=0, ai_sandbox_tenant_id="",
                       ai_sandbox_server_id=0, ai_sandbox_server_name="")
    return {"instance_id": instance["id"], "attached": False,
            "note": "Sandbox removed and its tenant key revoked; the workspace was redeployed in place."}


def status(instance) -> dict:
    """What the admin UI needs to render the toggle, without any secret.

    The URLs reported are the ones THIS workspace actually carries: a workspace attached to a
    registered server keeps that server's address, so showing the portal's legacy default here
    would misdescribe it (0.1.107).
    """
    server_id = int(db._row_get(instance, "ai_sandbox_server_id", 0) or 0)
    service_url = settings.ai_sandbox_url
    search_url = settings.ai_sandbox_search_url
    if server_id and registry_configured():
        try:
            for srv in list_servers().get("servers") or []:
                if int(srv.get("id") or 0) == server_id:
                    service_url = srv.get("service_url") or service_url
                    search_url = srv.get("search_url") or search_url
                    break
        except SandboxError:
            pass                      # the row is still the truth; the URLs fall back to defaults
    return {
        "instance_id": instance["id"],
        "attached": bool(db._row_get(instance, "ai_sandbox", 0)),
        "tenant_id": db._row_get(instance, "ai_sandbox_tenant_id", "") or "",
        "server_id": server_id,
        "server_name": db._row_get(instance, "ai_sandbox_server_name", "") or "",
        "sandbox_url": service_url,
        "search_url": search_url,
        "registry": {"configured": registry_configured(), "url": settings.sandbox_admin_url},
        "service": service_health(),
    }
