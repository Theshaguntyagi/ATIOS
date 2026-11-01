import json
import re

import httpx2
import pytest

from app.config import Settings
from app.models import OutboxEvent
from app.notify import FakeNotifier, TeamsWebhookNotifier
from app.worker import build_notifier
from app.worker import process_one as deliver_one
from tests.test_screens import w  # noqa: F401  (fixture)
from tests.test_web import DOMAIN, make_client


def as_(handle, **kw):
    c = make_client(**kw)
    c.get("/auth/dev-login", params={"email": f"{handle}@{DOMAIN}"})
    return c


def token(c):
    return re.search(r'<meta name="csrf" content="([^"]+)">', c.get("/").text).group(1)


def test_settings_page_admin_only_and_shows_urls_without_secrets(factory, w):  # noqa: F811
    assert as_("am").get("/settings").status_code == 403
    admin = as_("ad", base_url="https://atios.example", jira_site="https://x.atlassian.net",
                jira_api_token="SUPERSECRET-TOKEN", jira_webhook_secret="WH-SECRET")
    page = admin.get("/settings").text
    assert "https://atios.example/webhooks/jira" in page
    assert "https://atios.example/auth/callback" in page
    assert "SUPERSECRET" not in page and "WH-SECRET" not in page
    assert page.count("not configured") >= 3  # google, gmail, ai ... in a bare test config


def test_test_alert_is_queued_and_delivered(factory, w):  # noqa: F811
    from app.models import TeamMember

    with factory.begin() as s:
        s.get(TeamMember, w["admin"]).slack_user_id = "U_AD"
    admin = as_("ad")
    assert admin.post("/settings/test-message", data={"csrf": token(admin)}).status_code == 303
    notifier = FakeNotifier()
    while deliver_one(factory, notifier):  # the fixture's draft alert is queued first
        pass
    assert ("U_AD", "ATIOS test message: alerts reach you. ✅") in notifier.sent


def test_teams_mode_routes_alerts_by_name_to_the_channel(factory, w):  # noqa: F811
    from app.contracts import DispatchPayload  # noqa: F401
    from app.state_machine import dispatch_request

    with factory.begin() as s:
        dispatch_request(s, w["req"])
    notifier = FakeNotifier()
    settings = Settings(notify_backend="teams", teams_webhook_url="https://x")
    while deliver_one(factory, notifier, settings):
        pass
    dests = {d for d, _ in notifier.sent}
    # nobody has a Slack ID in this fixture, yet everyone is reachable in teams mode
    assert "teams:Amy" in dests  # draft-ready + unassigned ready task go to the AM
    with factory() as s:
        assert all(e.status.value == "sent" for e in s.query(OutboxEvent))


def test_teams_notifier_posts_adaptive_card():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(202)

    n = TeamsWebhookNotifier("https://teams.example/webhook")
    n._http = httpx2.Client(transport=httpx2.MockTransport(handler))
    n.send("teams:Dee", "Ready to start: Banner")
    text = seen[0]["attachments"][0]["content"]["body"][0]["text"]
    assert text == "**For Dee:** Ready to start: Banner"
    with pytest.raises(ValueError):
        TeamsWebhookNotifier("http://insecure")


def test_build_notifier_requires_config():
    with pytest.raises(SystemExit):
        build_notifier(Settings(notify_backend="teams", teams_webhook_url=""))
    with pytest.raises(SystemExit):
        build_notifier(Settings(notify_backend="slack", slack_bot_token=""))
