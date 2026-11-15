"""0.1.104: per-workspace switch for UNVERIFIED n8n community nodes.

n8n v3 ships `N8N_UNVERIFIED_PACKAGES_ENABLED=false` inside the image, so an install of any package
outside n8n's vetted registry answers

    400 Package <name> is not vetted for installation

Verified A/B on 3.2.0 (2026-11-15) with Steward's own `n8n-nodes-mnotify`: default -> 400, with the
env set to true -> 200 and the node types register. The flag gates INSTALLS and UPDATES only:
already-installed packages load either way (`n8n export:nodes` proved it with the env absent, false
and true), so turning it off never breaks a workflow that already uses such a node.

These tests use a fake Portainer and a captured db, so nothing is deployed. They pin:

  * the line lands INSIDE the n8n service, next to the runners flag, never in the runners sidecar
  * a legacy stack (no runners flag) still gets it, as the first env item of the n8n service
  * an existing line is updated in place, and the same value is a no-op
  * an ambiguous file (two copies of the line) aborts with the content untouched
  * the write path puts the value in BOTH the stack file and the stack env list, then verifies
  * the recorded flag is never mistaken for the live container value
"""
import pytest

from app.services import backup_ops, community_nodes


MODERN_STACK = """services:
  n8n:
    image: n8nio/n8n:3.2.0
    restart: unless-stopped
    environment:
      - NODE_OPTIONS=--max-old-space-size=384
      - N8N_RUNNERS_ENABLED=true
      - N8N_RUNNERS_MODE=external
    volumes:
      - n8n_data:/home/node/.n8n
  runners:
    image: n8nio/runners:3.2.0
    environment:
      - N8N_RUNNERS_TASK_BROKER_URI=http://n8n:5679
volumes:
  n8n_data:
"""

LEGACY_STACK = """services:
  n8n:
    image: n8nio/n8n:2.31.6
    environment:
      - NODE_OPTIONS=--max-old-space-size=384
      - N8N_BASIC_AUTH_ACTIVE=true
    volumes:
      - n8n_data:/home/node/.n8n
volumes:
  n8n_data:
"""


class FakeInstance(dict):
    """Mimics sqlite3.Row's `.keys()` check used by db._row_get."""

    def keys(self):
        return list(super().keys())


class FakePortainer:
    def __init__(self):
        self.content = MODERN_STACK
        self.env = [{"name": "N8N_ENCRYPTION_KEY", "value": "x"}]
        self.pushes = 0
        self.container_env = []

    # stack side
    def get_stack(self, stack_id):
        return {"Env": list(self.env)}

    def get_stack_file(self, stack_id):
        return self.content

    def update_stack_file(self, stack_id, env_id, content, env_vars):
        self.content = content
        self.env = list(env_vars)
        self.pushes += 1

    def list_stacks(self):
        return [{"Id": 94, "EndpointId": 8, "Name": "steward"}]

    # container side
    def get_container(self, env_id, cid):
        return {"Config": {"Env": list(self.container_env)}}


@pytest.fixture()
def pc(monkeypatch):
    fake = FakePortainer()
    monkeypatch.setattr(community_nodes, "PortainerClient", lambda: fake)
    return fake


def _inst(**kw):
    base = {"id": 24, "stack_name": "steward", "environment_id": 8, "stack_id": 94,
            "managed": 1, "allow_unverified_nodes": 0}
    base.update(kw)
    return FakeInstance(base)


def _capture_db(monkeypatch):
    calls = []

    def _update(iid, **fields):
        calls.append((iid, fields))

    monkeypatch.setattr(community_nodes.db, "update_instance", _update)
    monkeypatch.setattr(community_nodes.db, "_row_get",
                        lambda row, key, default=None: row.get(key, default))
    return calls


# --------------------------------------------------------------- file rewrites


def test_inserts_the_line_inside_the_n8n_service_next_to_the_runners_flag():
    new, change = community_nodes.rewrite(MODERN_STACK, True)
    assert change == "created"
    n8n_part, runners_part = new.split("  runners:", 1)
    assert "- N8N_UNVERIFIED_PACKAGES_ENABLED=true" in n8n_part
    assert "N8N_UNVERIFIED_PACKAGES_ENABLED" not in runners_part
    # it sits immediately after the runners flag, at the same indentation
    assert ("      - N8N_RUNNERS_ENABLED=true\n"
            "      - N8N_UNVERIFIED_PACKAGES_ENABLED=true\n") in new
    # nothing else moved
    assert new.replace("      - N8N_UNVERIFIED_PACKAGES_ENABLED=true\n", "") == MODERN_STACK


def test_updates_an_existing_line_in_place():
    content = MODERN_STACK.replace(
        "      - N8N_RUNNERS_ENABLED=true\n",
        "      - N8N_RUNNERS_ENABLED=true\n      - N8N_UNVERIFIED_PACKAGES_ENABLED=false\n")
    new, change = community_nodes.rewrite(content, True)
    assert change == "updated"
    assert "- N8N_UNVERIFIED_PACKAGES_ENABLED=true" in new
    assert "- N8N_UNVERIFIED_PACKAGES_ENABLED=false" not in new
    assert new.count("N8N_UNVERIFIED_PACKAGES_ENABLED") == 1


def test_same_value_is_a_no_op():
    content = MODERN_STACK.replace(
        "      - N8N_RUNNERS_ENABLED=true\n",
        "      - N8N_RUNNERS_ENABLED=true\n      - N8N_UNVERIFIED_PACKAGES_ENABLED=true\n")
    new, change = community_nodes.rewrite(content, True)
    assert change == "unchanged" and new == content


def test_legacy_stack_gets_the_line_as_the_first_env_item():
    new, change = community_nodes.rewrite(LEGACY_STACK, True)
    assert change == "created"
    assert ("    environment:\n"
            "      - N8N_UNVERIFIED_PACKAGES_ENABLED=true\n"
            "      - NODE_OPTIONS=--max-old-space-size=384\n") in new


def test_a_duplicated_line_aborts_without_touching_the_file():
    content = MODERN_STACK.replace(
        "      - N8N_RUNNERS_ENABLED=true\n",
        "      - N8N_RUNNERS_ENABLED=true\n"
        "      - N8N_UNVERIFIED_PACKAGES_ENABLED=false\n"
        "      - N8N_UNVERIFIED_PACKAGES_ENABLED=true\n")
    with pytest.raises(ValueError) as exc:
        community_nodes.rewrite(content, True)
    assert "expected at most 1" in str(exc.value)


def test_a_file_without_an_n8n_service_aborts():
    with pytest.raises(ValueError) as exc:
        community_nodes.rewrite("services:\n  other:\n    image: x\n", True)
    assert "no 'n8n:' service block" in str(exc.value)


def test_file_value_reads_the_line():
    assert community_nodes.file_value(MODERN_STACK) is None
    on = MODERN_STACK.replace(
        "      - N8N_RUNNERS_ENABLED=true\n",
        "      - N8N_RUNNERS_ENABLED=true\n      - N8N_UNVERIFIED_PACKAGES_ENABLED=TRUE\n")
    assert community_nodes.file_value(on) is True


# --------------------------------------------------------------- write path


def test_set_enabled_writes_file_and_env_list_then_verifies(pc, monkeypatch):
    calls = _capture_db(monkeypatch)
    result = community_nodes.set_enabled(_inst(), True)
    assert result["changed"] is True and result["allow"] is True
    assert pc.pushes == 1
    assert "- N8N_UNVERIFIED_PACKAGES_ENABLED=true" in pc.content
    assert {"name": "N8N_UNVERIFIED_PACKAGES_ENABLED", "value": "true"} in pc.env
    # the pre-existing env var survives
    assert {"name": "N8N_ENCRYPTION_KEY", "value": "x"} in pc.env
    assert calls and calls[-1][1]["allow_unverified_nodes"] == 1


def test_set_enabled_refuses_an_attached_workspace(pc, monkeypatch):
    _capture_db(monkeypatch)
    with pytest.raises(ValueError) as exc:
        community_nodes.set_enabled(_inst(managed=0), True)
    assert "not managed here" in str(exc.value)
    assert pc.pushes == 0


def test_set_enabled_is_a_no_op_when_the_stack_already_agrees(pc, monkeypatch):
    calls = _capture_db(monkeypatch)
    community_nodes.set_enabled(_inst(), True)
    pushes = pc.pushes
    result = community_nodes.set_enabled(_inst(allow_unverified_nodes=1), True)
    assert result["changed"] is False
    assert pc.pushes == pushes           # no second redeploy for a workspace already on
    assert calls[-1][1]["allow_unverified_nodes"] == 1


def test_set_enabled_fails_closed_when_the_file_did_not_land(pc, monkeypatch):
    _capture_db(monkeypatch)

    def _lying_update(stack_id, env_id, content, env_vars):
        pc.pushes += 1          # "accepted" the PUT but kept the old file

    monkeypatch.setattr(pc, "update_stack_file", _lying_update)
    with pytest.raises(ValueError) as exc:
        community_nodes.set_enabled(_inst(), True)
    assert "redeploy did not take" in str(exc.value)


# --------------------------------------------------------------- live truth


def test_live_value_reads_the_running_container(pc, monkeypatch):
    monkeypatch.setattr(backup_ops, "resolve_container", lambda inst, require_running=True: (8, "abc"))
    pc.container_env = ["PATH=/usr/bin", "N8N_UNVERIFIED_PACKAGES_ENABLED=true"]
    assert community_nodes.live_value(_inst()) is True
    pc.container_env = ["PATH=/usr/bin", "N8N_UNVERIFIED_PACKAGES_ENABLED=false"]
    assert community_nodes.live_value(_inst()) is False


def test_live_value_applies_the_v3_default_when_the_line_is_absent(pc, monkeypatch):
    monkeypatch.setattr(backup_ops, "resolve_container", lambda inst, require_running=True: (8, "abc"))
    pc.container_env = ["PATH=/usr/bin"]      # no line at all: n8n v3 default is disabled
    assert community_nodes.live_value(_inst()) is False


def test_live_value_is_unknown_when_the_container_cannot_be_read(pc, monkeypatch):
    monkeypatch.setattr(backup_ops, "resolve_container", lambda inst, require_running=True: None)
    assert community_nodes.live_value(_inst()) is None


def test_state_reports_a_mismatch_between_record_and_container(pc, monkeypatch):
    monkeypatch.setattr(backup_ops, "resolve_container", lambda inst, require_running=True: (8, "abc"))
    pc.container_env = ["N8N_UNVERIFIED_PACKAGES_ENABLED=false"]
    state = community_nodes.state(_inst(allow_unverified_nodes=1))
    assert state["allow"] is True and state["live"] is False and state["matches"] is False
