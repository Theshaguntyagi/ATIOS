import re

import pytest
from sqlalchemy import select

from app.audit import member_actor
from app.enums import TaskStatus as S
from app.models import AuditEvent, TaskAttachment
from app.state_machine import dispatch_request, transition_status
from app.storage import LocalStorage
from tests.test_screens import w  # noqa: F401  (fixture)
from tests.test_web import DOMAIN, make_client


def as_(handle, tmp_path):
    c = make_client(upload_dir=str(tmp_path))
    assert c.get("/auth/dev-login", params={"email": f"{handle}@{DOMAIN}"}).status_code == 303
    return c


def token(c):
    return re.search(r'<meta name="csrf" content="([^"]+)">', c.get("/").text).group(1)


def dispatched(factory, w):  # noqa: F811
    with factory.begin() as s:
        dispatch_request(s, w["req"], actor=member_actor(w["am"]))


# ---------------------------------------------------------------- audit


def test_every_status_change_is_audited_with_actor(factory, w):  # noqa: F811
    dispatched(factory, w)
    with factory.begin() as s:
        transition_status(s, w["t1"], S.IN_PROGRESS, actor=member_actor(w["am"]))
        transition_status(s, w["t1"], S.DONE, actor=member_actor(w["am"]))
    with factory() as s:
        rows = s.execute(select(AuditEvent).order_by(AuditEvent.id)).scalars().all()
    by = [(e.entity_type, e.entity_id, e.action, e.actor, e.data) for e in rows]
    am = member_actor(w["am"])
    assert ("request", w["req"], "drafted", "system:engine", {"task_count": 2}) in by
    assert ("request", w["req"], "dispatched", am, {"task_count": 2}) in by
    assert ("task", w["t1"], "status_changed", am, {"from": "ready", "to": "in_progress"}) in by
    # the cascade is attributed to the engine and linked to its cause
    assert ("task", w["t2"], "status_changed", "system:engine",
            {"from": "blocked", "to": "ready", "because_of_task": w["t1"]}) in by


def test_task_page_shows_history_and_comments(factory, w, tmp_path):  # noqa: F811
    dispatched(factory, w)
    am = as_("am", tmp_path)
    t = token(am)
    am.post(f"/tasks/{w['t1']}/status", data={"csrf": t, "to": "in_progress"})
    r = am.post(f"/tasks/{w['t1']}/comments", data={"csrf": t, "body": "Draft headline <b>v1</b>"})
    assert r.status_code == 303
    page = am.get(f"/tasks/{w['t1']}").text
    assert "ready → in progress" in page and "Amy" in page
    assert "Draft headline &lt;b&gt;v1&lt;/b&gt;" in page  # escaped, not rendered as HTML


def test_member_cannot_comment_on_others_task(factory, w, tmp_path):  # noqa: F811
    dispatched(factory, w)
    eve = as_("eve", tmp_path)
    r = eve.post(f"/tasks/{w['t2']}/comments", data={"csrf": token(eve), "body": "hi"})
    assert r.status_code == 403


# ---------------------------------------------------------------- attachments


def test_upload_and_download_is_safe(factory, w, tmp_path):  # noqa: F811
    dispatched(factory, w)
    dee = as_("dee", tmp_path)
    evil = b"<html><script>alert(1)</script></html>"
    r = dee.post(f"/tasks/{w['t2']}/attachments", data={"csrf": token(dee)},
                 files={"file": ("../../etc/passwd<x>.html", evil, "text/html")})
    assert r.status_code == 303
    with factory() as s:
        att = s.scalars(select(TaskAttachment)).one()
    assert att.original_name == "passwd<x>.html"  # path stripped, kept only as metadata
    assert att.storage_key.isalnum() and (tmp_path / att.storage_key).read_bytes() == evil

    r = dee.get(f"/attachments/{att.id}")
    assert r.status_code == 200 and r.content == evil
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment;")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]


def test_download_requires_task_visibility(factory, w, tmp_path):  # noqa: F811
    dispatched(factory, w)
    dee = as_("dee", tmp_path)
    dee.post(f"/tasks/{w['t2']}/attachments", data={"csrf": token(dee)},
             files={"file": ("brief.pdf", b"%PDF-1.4", "application/pdf")})
    with factory() as s:
        att_id = s.scalars(select(TaskAttachment.id)).one()
    assert as_("eve", tmp_path).get(f"/attachments/{att_id}").status_code == 403
    assert make_client(upload_dir=str(tmp_path)).get(f"/attachments/{att_id}").status_code == 303


def test_upload_limits_and_permissions(factory, w, tmp_path):  # noqa: F811
    dispatched(factory, w)
    small = make_client(upload_dir=str(tmp_path), max_upload_mb=1)
    small.get("/auth/dev-login", params={"email": f"dee@{DOMAIN}"})
    t = token(small)
    big = b"x" * (1024 * 1024 + 1)
    assert small.post(f"/tasks/{w['t2']}/attachments", data={"csrf": t},
                      files={"file": ("big.bin", big)}).status_code == 413
    assert small.post(f"/tasks/{w['t2']}/attachments", data={"csrf": t},
                      files={"file": ("empty.txt", b"")}).status_code == 400
    bo = as_("bo", tmp_path)  # other client's AM can view but not upload
    assert bo.post(f"/tasks/{w['t2']}/attachments", data={"csrf": token(bo)},
                   files={"file": ("x.txt", b"x")}).status_code == 403


@pytest.mark.parametrize("key", ["../x", "a/b", "", "..", "abc.def"])
def test_local_storage_rejects_unsafe_keys(tmp_path, key):
    with pytest.raises(ValueError):
        LocalStorage(tmp_path).get(key)
