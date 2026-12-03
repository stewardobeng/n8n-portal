# Tests: an update must not leave a stopped workspace running (0.1.109, 2026-12-03).
#
# Why this file exists: leftover queued rows from the endpoint-4 outage were processed
# against parked legacy workspaces. Changing the image redeploys the stack, and Portainer
# starts the containers as part of that, so four workspaces the portal reported as
# `stopped` came back serving: memory disappeared and the rows disagreed with the host.
#
# The rule: remember the state the workspace was in when the update began, and put it
# back into that state once the update is verified. A running workspace must stay running.
import sys

import pytest

from app import db
from app.config import settings
from app.services import update_queue as uq

TARGET = {"version": "3.4.3", "image": "n8nio/n8n:3.4.3", "source": "release"}


@pytest.fixture
def q_db(tmp_path, monkeypatch):
    sys.path.insert(0, str(tmp_path))
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "q.db"))
    monkeypatch.setattr(settings, "update_verify_timeout_seconds", 1)
    db.init_db()
    return tmp_path


def _account(email="parking@steprotech.com", sub="parking"):
    return db.create_account(email, sub, "Parking", first_name="P", last_name="K")


def _inst(account_id, status, name="parkme", stack_id=59):
    return db.create_instance(
        account_id=account_id, stack_name=name, environment_id=4,
        environment_name="n8n-cloud", port=32795,
        domain=f"{name}.steprotech.com", basic_auth_user="",
        basic_auth_password="", n8n_encryption_key="", stack_id=stack_id,
        container_id="a" * 64, managed=1, status=status,
    )


def _queue(iid, monkeypatch):
    monkeypatch.setattr(uq, "latest_target", lambda force=False: dict(TARGET))
    res = uq.queue_workspaces([iid], requested_by="admin")
    assert res["ok"], res
    return res["queued"][0]["queue_id"]


def _note(qid):
    """sqlite3.Row has no .get(); read the note defensively."""
    row = uq.get_row(qid)
    return (row["note"] or "") if row else ""


def _pin_update(monkeypatch, *, verify_ok=True, live_read=True, detail="verified running 3.4.3"):
    from app.services import backup_ops
    from app.services.portainer_client import PortainerClient

    calls = {"stopped_stacks": [], "stopped_containers": [], "image_updates": []}

    monkeypatch.setattr(backup_ops, "current_image", lambda inst: "n8nio/n8n:3.4.2")
    monkeypatch.setattr(backup_ops, "current_version",
                        lambda inst, allow_exec=True: {"version": "3.4.2", "source": "exec"})

    def fake_update_image(instance, image):
        calls["image_updates"].append(image)
        return image

    monkeypatch.setattr(backup_ops, "update_instance_image", fake_update_image)
    monkeypatch.setattr(uq, "verify_update",
                        lambda inst, target_version, **kw: (verify_ok, detail, "3.4.3", live_read))
    monkeypatch.setattr(PortainerClient, "image_present", lambda self, e, i: True)
    monkeypatch.setattr(PortainerClient, "stop_stack",
                        lambda self, stack_id, endpoint_id: calls["stopped_stacks"].append(stack_id))
    monkeypatch.setattr(PortainerClient, "stop_container",
                        lambda self, endpoint_id, cid: calls["stopped_containers"].append(cid))
    monkeypatch.setattr(uq, "_email_customer_done", lambda *a, **k: None)
    return calls


# ---- 1. a stopped workspace is updated and stopped again ----------------------

def test_stopped_workspace_is_parked_again_after_a_good_update(q_db, monkeypatch):
    aid = _account()
    iid = _inst(aid, "stopped")
    qid = _queue(iid, monkeypatch)
    calls = _pin_update(monkeypatch)

    res = uq.process_row(qid)

    assert res["ok"] is True
    assert calls["image_updates"] == ["n8nio/n8n:3.4.3"], "the update must still be applied"
    assert calls["stopped_stacks"] == [59], "the stack must be stopped again"
    row = db.get_instance(iid)
    assert row["status"] == "stopped", "the row must not be left claiming it is running"
    q = uq.get_row(qid)
    assert q["status"] == "done"
    assert "stopped again" in _note(qid)


# ---- 2. a running workspace is left running ----------------------------------

def test_running_workspace_is_not_stopped_by_an_update(q_db, monkeypatch):
    aid = _account("running@steprotech.com", "running")
    iid = _inst(aid, "running", name="keepme", stack_id=21)
    qid = _queue(iid, monkeypatch)
    calls = _pin_update(monkeypatch)

    res = uq.process_row(qid)

    assert res["ok"] is True
    assert calls["image_updates"] == ["n8nio/n8n:3.4.3"]
    assert calls["stopped_stacks"] == [], "a running workspace must not be switched off"
    assert db.get_instance(iid)["status"] == "running"


# ---- 3. a failed verification that rolls back still leaves it stopped --------

def test_rolled_back_update_still_parks_a_stopped_workspace(q_db, monkeypatch):
    aid = _account("rollback@steprotech.com", "rollback")
    iid = _inst(aid, "stopped", name="rollme", stack_id=54)
    qid = _queue(iid, monkeypatch)
    calls = _pin_update(monkeypatch, verify_ok=False, live_read=True,
                        detail="expected 3.4.3 but the workspace is running 3.4.2 after 7 minutes")

    res = uq.process_row(qid)

    assert res["ok"] is False
    assert calls["image_updates"][-1] == "n8nio/n8n:3.4.2", "rollback must restore the old image"
    assert calls["stopped_stacks"] == [54], "the rollback leaves it running too, so park it again"
    assert db.get_instance(iid)["status"] == "stopped"
    assert "stopped again" in _note(qid)


# ---- 4. an unreadable workspace is never stopped or rolled back --------------

def test_unverified_workspace_is_left_alone(q_db, monkeypatch):
    aid = _account("unread@steprotech.com", "unread")
    iid = _inst(aid, "stopped", name="unreadme", stack_id=53)
    qid = _queue(iid, monkeypatch)
    calls = _pin_update(monkeypatch, verify_ok=False, live_read=False,
                        detail="the portal could not read this workspace's container at all")

    res = uq.process_row(qid)

    assert res["ok"] is False
    assert res.get("unverified") is True
    assert calls["stopped_stacks"] == [], "never touch a workspace we could not read"


# ---- 5. an "already current" update heals a stale stored image ----------------

def test_already_current_heals_a_stale_row_image(q_db, monkeypatch):
    """The row must not keep a tag the container does not have."""
    from app.services import backup_ops
    from app.services.portainer_client import PortainerClient

    aid = _account("heal@steprotech.com", "heal")
    iid = _inst(aid, "running", name="healme", stack_id=28)
    db.update_instance(iid, image="n8nio/n8n:3.4.2")   # stale, the container runs 3.4.3

    monkeypatch.setattr(backup_ops, "current_image", lambda inst: "n8nio/n8n:3.4.3")
    monkeypatch.setattr(backup_ops, "current_version",
                        lambda inst, allow_exec=True: {"version": "3.4.3", "source": "image-label"})
    monkeypatch.setattr(PortainerClient, "stop_stack",
                        lambda self, s, e: (_ for _ in ()).throw(AssertionError("must not stop")))

    qid = _queue(iid, monkeypatch)
    res = uq.process_row(qid)

    assert res == {"ok": True, "note": "already current"}
    assert db.get_instance(iid)["image"] == "n8nio/n8n:3.4.3", "the stale row image must be healed"
