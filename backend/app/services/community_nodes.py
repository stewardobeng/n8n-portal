"""Unverified n8n community nodes: one switch per workspace.

n8n v3 changed a default: `N8N_UNVERIFIED_PACKAGES_ENABLED` ships as `false` inside the image
(`dist/modules/community-packages/community-packages.config.js`), so an install of any package that
is not in n8n's vetted registry answers

    400 Package <name> is not vetted for installation

Verified A/B on 3.2.0 (2026-11-15) with `n8n-nodes-mnotify`: default -> 400; with
`N8N_UNVERIFIED_PACKAGES_ENABLED=true` -> 200 and the node types register.

Two things this module is deliberately NOT allowed to claim:

1. **The DB column is the operator's intent, never the truth.** `instances.allow_unverified_nodes`
   records what was asked for. What the workspace actually allows is read from the RUNNING
   container's own environment, and the two are reported side by side so a stack edit that never
   deployed cannot look like a successful toggle (same rule as the version reader, 0.1.80).
2. **Already-installed unverified packages keep loading either way.** Measured on one volume:
   `n8n export:nodes` reported the package's node types with the env absent, `=false` and `=true`.
   Loading has its own switch (`N8N_COMMUNITY_PACKAGES_PREVENT_LOADING`). So this flag gates
   installs and updates only, and turning it off never breaks a workflow that already uses a node.

Write path is the proven per-workspace one (see `plan_switch.py`): rewrite the LIVE stack file so
state the template knows nothing about survives (runner sidecar, pinned image, per-stack env), PUT
the stack with its existing env list, then read both back. Portainer recreates the container against
the same named volume, so workflows, credentials and history are preserved and the workspace blinks
for roughly 10 to 30 seconds.
"""
from __future__ import annotations

import json
import logging
import re

from .. import db
from .portainer_client import PortainerClient

log = logging.getLogger(__name__)

ENV_NAME = "N8N_UNVERIFIED_PACKAGES_ENABLED"
# Insertion anchor: every modern tenant stack carries this line inside the n8n service's
# environment block, so a new env line lands next to it rather than at the end of the file
# (which for a stack with a runners service would attach it to the wrong service).
ANCHOR = "- N8N_RUNNERS_ENABLED=true"
LINE_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)-\s*N8N_UNVERIFIED_PACKAGES_ENABLED=(?P<value>\S*)[ \t]*$")
N8N_SERVICE_HEADER = re.compile(r"(?m)^(?P<indent>[ \t]*)n8n:\s*$")
ENVIRONMENT_HEADER = re.compile(r"(?m)^(?P<indent>[ \t]*)environment:\s*$")

# Read community packages straight out of the workspace's own SQLite. The n8n image ships the
# `sqlite3` node module (NOT better-sqlite3), so this is the only driver that resolves.
INSTALLED_PACKAGES_JS = (
    "const D=require('/usr/local/lib/node_modules/n8n/node_modules/sqlite3');"
    "const d=new D.Database('/home/node/.n8n/database.sqlite',D.OPEN_READONLY);"
    "d.all('select packageName, installedVersion from installed_packages',function(e,r){"
    "if(e){console.log(JSON.stringify({error:e.message}));return;}"
    "console.log(JSON.stringify(r||[]));});"
)


def _truth(value) -> bool | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return None


def recorded(instance) -> bool:
    """The operator's recorded intent for this workspace."""
    return bool(db._row_get(instance, "allow_unverified_nodes", 0))


# --------------------------------------------------------------- stack file edits


def rewrite(content: str, enabled: bool) -> tuple[str, str]:
    """Return (new content, change) where change is created|updated|unchanged.

    Fails closed: an ambiguous file (two copies of the line, or no place to put one) raises and
    leaves the caller's content untouched, because a half-edited compose is worse than none.
    """
    want = "true" if enabled else "false"
    matches = list(LINE_RE.finditer(content))
    if len(matches) > 1:
        raise ValueError(
            "The stack file has %d %s lines, expected at most 1; nothing was changed."
            % (len(matches), ENV_NAME))
    if matches:
        match = matches[0]
        if match.group("value").strip() == want:
            return content, "unchanged"
        return (content[: match.start("value")] + want + content[match.end("value"):],
                "updated")

    anchors = [m.start() for m in re.finditer(re.escape(ANCHOR), content)]
    if len(anchors) == 1:
        idx = anchors[0]
        line_start = content.rfind("\n", 0, idx) + 1
        indent_match = re.match(r"[ \t]*", content[line_start:])
        line_indent = indent_match.group(0) if indent_match else ""
        eol = content.find("\n", idx)
        insert_at = (eol + 1) if eol >= 0 else len(content)
        return (content[:insert_at]
                + line_indent + "- %s=%s\n" % (ENV_NAME, want)
                + content[insert_at:], "created")
    if len(anchors) > 1:
        raise ValueError(
            "The stack file carries %d %s anchors, so a safe insertion point cannot be "
            "chosen; nothing was changed." % (len(anchors), ANCHOR.strip()))

    # Legacy stacks (first-generation files) have no runners flag: insert as the FIRST item of
    # the n8n service's environment block instead.
    svc = N8N_SERVICE_HEADER.search(content)
    if not svc:
        raise ValueError(
            "The stack file has no 'n8n:' service block; nothing was changed.")
    env_header = None
    for candidate in ENVIRONMENT_HEADER.finditer(content, svc.end()):
        indent = len(candidate.group("indent"))
        if indent > len(svc.group("indent")):
            env_header = candidate
            break
    if not env_header:
        raise ValueError(
            "The n8n service has no environment block to insert into; nothing was changed.")
    eol = content.find("\n", env_header.end())
    insert_at = (eol + 1) if eol >= 0 else len(content)
    child_indent = env_header.group("indent") + "  "
    return content[:insert_at] + child_indent + "- %s=%s\n" % (ENV_NAME, want) + content[insert_at:], "created"


def file_value(content: str) -> bool | None:
    """What the stack FILE says, or None when it carries no line at all."""
    matches = list(LINE_RE.finditer(content))
    if len(matches) != 1:
        return None
    return _truth(matches[0].group("value"))


# --------------------------------------------------------------- live state


def live_value(instance, pc: PortainerClient | None = None) -> bool | None:
    """What the RUNNING container actually has, or None when it cannot be read.

    None is not False: an unreadable container must never be reported as "blocked".
    """
    from . import backup_ops

    try:
        pc = pc or PortainerClient()
        resolved = backup_ops.resolve_container(instance)
    except Exception as exc:  # noqa: BLE001
        log.warning("community nodes: container resolve failed for %s: %s",
                    instance["stack_name"], exc)
        return None
    if not resolved:
        return None
    env_id, cid = resolved
    try:
        insp = pc.get_container(env_id, cid)
    except Exception as exc:  # noqa: BLE001
        log.warning("community nodes: inspect failed for %s: %s", instance["stack_name"], exc)
        return None
    for entry in (insp.get("Config") or {}).get("Env") or []:
        name, _, value = str(entry).partition("=")
        if name == ENV_NAME:
            return _truth(value)
    # No line at all means n8n's own default applies, and in v3 that default is disabled.
    return False


def installed_packages(instance) -> list[dict]:
    """Community packages the workspace has installed (read-only, best effort)."""
    from . import backup_ops

    try:
        pc = PortainerClient()
        resolved = backup_ops.resolve_container(instance)
        if not resolved:
            return []
        env_id, cid = resolved
        raw = pc.exec_in_container(env_id, cid, ["node", "-e", INSTALLED_PACKAGES_JS],
                                   timeout=45.0)
    except Exception as exc:  # noqa: BLE001
        log.warning("community nodes: installed package read failed for %s: %s",
                    instance["stack_name"], exc)
        return []
    text = (raw or b"").decode("utf-8", "replace").strip()
    line = next((ln for ln in reversed(text.splitlines()) if ln.strip().startswith("[")), "")
    try:
        rows = json.loads(line) if line else []
    except ValueError:
        return []
    return [r for r in rows if isinstance(r, dict) and r.get("packageName")]


def state(instance) -> dict:
    """Everything the admin page needs to show one switch honestly.

    `allow` is the recorded intent, `live` is the container, and `matches` is False when the two
    disagree (an edit that never deployed, or a stack changed outside the portal).
    """
    live = live_value(instance)
    allow = recorded(instance)
    return {
        "instance_id": int(instance["id"]),
        "allow": allow,
        "live": live,
        "matches": (live is not None and live == allow),
    }


# --------------------------------------------------------------- write path


def _stack_ids(instance, pc: PortainerClient) -> tuple[int, int]:
    """(stack_id, endpoint_id), resolving a missing stack_id by name."""
    env = int(instance["environment_id"])
    stack_id = db._row_get(instance, "stack_id", None)
    if not stack_id or int(stack_id) <= 0:
        for s in pc.list_stacks():
            if (int(s.get("EndpointId", 0)) == env
                    and s.get("Name") == instance["stack_name"]):
                stack_id = s.get("Id")
                break
        if stack_id:
            db.update_instance(instance["id"], stack_id=stack_id)
        else:
            raise ValueError(
                "This workspace has no Portainer stack record, so its community-node setting "
                "cannot be changed from the portal.")
    return int(stack_id), env


def set_enabled(instance, enabled: bool) -> dict:
    """Turn the switch on or off for ONE workspace.

    Recreates the stack against the same volume (brief restart). Refuses attached workspaces
    (`managed=0`) whose compose the portal does not own: writing their file would fight whatever
    manages them.
    """
    if db._row_get(instance, "managed", 1) == 0:
        raise ValueError(
            "This workspace was attached from outside the portal, so its compose file is not "
            "managed here. Change it where it is managed instead.")
    enabled = bool(enabled)
    pc = PortainerClient()
    stack_id, env = _stack_ids(instance, pc)
    detail = pc.get_stack(stack_id) or {}
    env_vars = list(detail.get("Env") or [])
    content = pc.get_stack_file(stack_id)
    new_content, change = rewrite(content, enabled)

    wanted = "true" if enabled else "false"
    had_env = False
    for entry in env_vars:
        if entry.get("name") == ENV_NAME:
            had_env = True
            entry["value"] = wanted
    if not had_env:
        env_vars.append({"name": ENV_NAME, "value": wanted})

    if change == "unchanged" and had_env:
        db.update_instance(instance["id"], allow_unverified_nodes=1 if enabled else 0)
        return {"instance_id": instance["id"], "changed": False, "allow": enabled,
                "note": "The stack already carries this setting; only the record was updated."}

    pc.update_stack_file(stack_id, env, new_content, env_vars)

    # Verify from the source of truth: read the file back, then the stack env list.
    verify_file = pc.get_stack_file(stack_id)
    landed = file_value(verify_file)
    if landed is not enabled:
        raise ValueError(
            "The redeploy did not take: %s in the stack file reads %r after the update."
            % (ENV_NAME, landed))
    verify_env = {e.get("name"): e.get("value")
                  for e in ((pc.get_stack(stack_id) or {}).get("Env") or [])}
    if _truth(verify_env.get(ENV_NAME)) is not enabled:
        raise ValueError(
            "The stack file landed but the stack env list still reads %r for %s."
            % (verify_env.get(ENV_NAME), ENV_NAME))

    db.update_instance(instance["id"], allow_unverified_nodes=1 if enabled else 0)
    log.info("community nodes: %s now %s for %s",
             ENV_NAME, wanted, instance["stack_name"])
    return {"instance_id": instance["id"], "changed": True, "allow": enabled,
            "change": change,
            "note": "Stack redeployed against the same volume, so workspace data was preserved."}
