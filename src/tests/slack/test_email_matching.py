from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app import slack


@pytest.fixture
def setup(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (slack.Person.__table__, slack.User.__table__, slack.State.__table__):
        table.create(engine)
    monkeypatch.setenv("FLOCKI_SLACK_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_SLACK_CLIENT_ID", "test-client")
    monkeypatch.setenv("FLOCKI_SLACK_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("FLOCKI_SLACK_REDIRECT", "https://flocki.example/settings/integrations/slack")
    slack_users = []
    monkeypatch.setattr(slack, "has", lambda _db, actor, perm: actor.admin and perm == "integrations.manage")
    monkeypatch.setattr(slack, "pages", lambda *_a, **_kw: iter(slack_users))
    db = Session(engine)
    try:
        yield db, SimpleNamespace(id=99, admin=True), slack_users
    finally:
        db.close()
        engine.dispose()


def reopen(db):
    bind = db.get_bind()
    db.close()
    return Session(bind=bind)


def local(db, uid, email, **options):
    if "person_id" not in options:
        db.add(slack.Person(id=100 + uid, first_name=f"Person {uid}", email=email))
        options["person_id"] = 100 + uid
    db.add(slack.User(**{**dict(id=uid, first_name=f"Person {uid}", email=email, password="fixture"), **options}))


def member(uid, email, **options):
    return dict(id=uid, name=uid, team_id="TDEMO", profile={"email": email}, **options)


def install(db, *, email=True, **overrides):
    config = dict(team="TDEMO", name="Church", bot="UAPP", install="original", token="old",
                  enabled=False, routes=[{"owner": "role:7"}], scopes=[slack.EMAIL_SCOPE] if email else [])
    slack.put(db, "config", {**config, **overrides})
    db.commit()


def test_email_preview_excludes_conflicts_and_only_commits_selected_pairs(setup):
    db, admin, users = setup
    install(db)
    local(db, 1, " One@Example.com ")
    local(db, 2, "two@example.com")
    local(db, 3, "bad@example.com", enabled=False)
    local(db, 4, "dup@example.com")
    local(db, 5, "DUP@example.com")
    local(db, 6, "dup-slack@example.com")
    local(db, 7, "guest@example.com")
    local(db, 8, "pending@example.com")
    local(db, 9, "invited@example.com", password=None)
    local(db, 10, "wrong-workspace@example.com")
    db.add(slack.Person(id=11, first_name="Archived", lifecycle_status="archived"))
    local(db, 11, "archive@example.com", person_id=11)
    slack.put(db, "link:8", dict(uid=8, install="original", member="UP", verified=False, expires=10**12))
    db.commit()
    users.extend([member("U1", "one@example.com"), member("U2", "two@example.com"),
                  member("U3", "bad@example.com"), member("U4", "dup@example.com"),
                  member("U6", "dup-slack@example.com"), member("U66", "dup-slack@example.com"),
                  member("UG", "guest@example.com", is_restricted=True), member("UP", "pending@example.com"),
                  member("UI", "invited@example.com"), member("UA", "archive@example.com"),
                  {**member("UX", "wrong-workspace@example.com"), "team_id": "TOTHER"}])
    preview = slack.preview_email_matches(db, admin)
    db = reopen(db)
    assert [m["person_id"] for m in preview] == [101, 102, 103, 109]
    assert "@example.com" not in str(preview)
    assert slack.links(db, slack.read(db)) == {}
    assert slack.apply_email_matches(slack.EmailMatchSelection(proofs=[preview[0]["proof"]]), db, admin) == {"linked": 1}
    db = reopen(db)
    assert slack.links(db, slack.read(db)) == {1: "U1"}
    assert slack.read(db, "person-link:101")["verified_by"] == admin.id
    assert not slack.read(db, "link:1")
    assert slack.read(db, "link:8")["member"] == "UP"


def test_email_apply_rechecks_all_pairs_and_permissions(setup):
    db, admin, users = setup
    install(db)
    local(db, 1, "one@example.com")
    local(db, 2, "two@example.com")
    db.commit()
    users.extend([member("U1", "one@example.com"), member("U2", "two@example.com")])
    choices = slack.EmailMatchSelection(proofs=[m["proof"] for m in slack.preview_email_matches(db, admin)])
    db = reopen(db)
    with pytest.raises(HTTPException) as denied:
        slack.apply_email_matches(choices, db, SimpleNamespace(id=100, admin=False))
    assert denied.value.status_code == 403
    users[1]["profile"]["email"] = "new@example.com"
    with pytest.raises(HTTPException) as conflict:
        slack.apply_email_matches(choices, db, admin)
    db = reopen(db)
    assert conflict.value.status_code == 409
    assert slack.links(db, slack.read(db)) == {}
    install(db, email=False)
    with pytest.raises(HTTPException) as missing:
        slack.preview_email_matches(db, admin)
    assert missing.value.status_code == 409


@pytest.mark.parametrize("changed", [None, "team", "bot", "scope", "base_scope"])
def test_reconnect_keeps_existing_links_and_rejects_the_wrong_workspace(setup, monkeypatch, changed):
    db, actor, _ = setup
    install(db, email=False, enabled=True)
    slack.put(db, "link:1", dict(uid=1, install="original", member="U1", verified=True))
    db.commit()
    url = slack.change("reconnect", {}, db, actor)
    query = parse_qs(urlparse(url).query)
    assert slack.EMAIL_SCOPE in query["scope"][0].split(",")
    response = dict(ok=True, team={"id":"TDEMO","name":"Church"}, bot_user_id="UAPP",
                    access_token="authorized-token", scope=slack.BASE_SCOPES+","+slack.EMAIL_SCOPE)
    if changed == "team":
        response["team"] = {"id":"TOTHER","name":"Other"}
    elif changed == "bot":
        response["bot_user_id"] = "UOTHER"
    elif changed == "scope":
        response["scope"] = slack.BASE_SCOPES
    elif changed == "base_scope":
        response["scope"] = slack.EMAIL_SCOPE
    monkeypatch.setattr(slack.requests, "post", lambda *_a, **_kw: SimpleNamespace(json=lambda: response))
    payload = {"code":"test", "state":query["state"][0]}
    if changed:
        with pytest.raises(HTTPException):
            slack.change("authorize", payload, db, actor)
        db = reopen(db)
        assert slack.read(db)["token"] == "old"
        assert not slack.email_matching(slack.read(db))
    else:
        slack.change("authorize", payload, db, actor)
        db = reopen(db)
        c = slack.read(db)
        assert slack.email_matching(c)
        assert Fernet(slack.setting("KEY")).decrypt(c["token"].encode()) == b"authorized-token"
        assert slack.read(db, "oauth:99") == {}
    c = slack.read(db)
    assert c["enabled"] is True and c["routes"] == [{"owner": "role:7"}]
    assert c["install"] == "original" and slack.links(db, c) == {1: "U1"}


def test_unique_profile_only_match_is_reviewed_and_does_not_grant_account_access(setup):
    db, admin, users = setup
    install(db)
    db.add(slack.Person(id=12, first_name="Pat", email="profile@example.org"))
    db.add(slack.Person(id=13, first_name="Other", email="shared@example.org"))
    db.add(slack.Person(id=14, first_name="Third", email="shared@example.org"))
    db.commit()
    users.extend([member("U12", "PROFILE@example.org"), member("U13", "shared@example.org")])
    match, = slack.preview_email_matches(db, admin)
    db = reopen(db)
    assert match["person_id"] == 12 and "uid" not in match
    slack.apply_email_matches(slack.EmailMatchSelection(proofs=[match["proof"]]), db, admin)
    db = reopen(db)
    assert slack.links(db, slack.read(db)) == {}
    assert slack.read(db, "person-link:12")["member"] == "U12"
    assert slack.preview_email_matches(db, admin) == []
    db = reopen(db)
    slack.change("unlink-profile", {"person_id": 12}, db, admin)
    assert slack.read(db, "person-link:12") == {}


def test_new_connection_requests_email_matching_by_default(setup):
    db, actor, _ = setup
    url = slack.change("connect", {}, db, actor)
    assert slack.EMAIL_SCOPE in parse_qs(urlparse(url).query)["scope"][0].split(",")


@pytest.mark.parametrize("change", ["email", "occupied", "connection"])
def test_bulk_approval_revalidates_local_state_after_slack_io(setup, monkeypatch, change):
    db, actor, users = setup
    install(db)
    local(db, 1, "one@example.com")
    local(db, 2, "two@example.com")
    db.commit()
    users.extend([member("U1", "one@example.com"), member("U2", "two@example.com")])
    choices = slack.EmailMatchSelection(proofs=[m["proof"] for m in slack.preview_email_matches(db, actor)])
    db = reopen(db)
    bind = db.get_bind()

    def changed_directory(*_args):
        with Session(bind) as concurrent:
            if change == "email":
                concurrent.get(slack.Person, 102).email = "changed@example.com"
            elif change == "occupied":
                slack.put(concurrent, "link:2", dict(uid=2, install="original", member="U2", verified=True))
            else:
                install(concurrent, install="new-install")
            concurrent.commit()
        return iter(users)

    monkeypatch.setattr(slack, "slack_members", changed_directory)
    with pytest.raises(HTTPException) as conflict:
        slack.apply_email_matches(choices, db, actor)
    assert conflict.value.status_code == 409
    db = reopen(db)
    assert not slack.read(db, "link:1")
    assert slack.links(db, slack.read(db)) == ({2: "U2"} if change == "occupied" else {})


def test_people_email_not_login_email_and_future_account_association(setup):
    db, actor, members = setup
    install(db)
    # The user ID collides with a different person ID. Only the real person
    # association can grant a corresponding verified account destination.
    db.add_all([slack.Person(id=10, first_name="Jo", email="jo@example.org"),
                slack.Person(id=20, first_name="Other", email="other@example.org")])
    local(db, 10, "jo@example.org", person_id=20)
    local(db, 99, "no-person@example.org", person_id=None)
    db.commit()
    members.extend([member("UJO", "jo@example.org"), member("UNONE", "no-person@example.org")])
    match, = slack.preview_email_matches(db, actor)
    assert match["person_id"] == 10 and "uid" not in match
    db = reopen(db)
    slack.apply_email_matches(slack.EmailMatchSelection(proofs=[match["proof"]]), db, actor)
    db = reopen(db)
    assert slack.links(db, slack.read(db)) == {}
    assert slack.read(db, "person-link:10")["member"] == "UJO"
    local(db, 30, "different-login@example.org", person_id=10)
    db.commit()
    assert slack.links(db, slack.read(db)) == {30: "UJO"}
    from src.app.domain_events.router import dm_member
    assert dm_member(db, 30) == "UJO"
    assert dm_member(db, 10) is None
    slack.put(db, "mute:30", {"value": True})
    db.commit()
    assert dm_member(db, 30) is None
    db.get(slack.Person, 10).email = "new@example.org"
    db.commit()
    assert slack.links(db, slack.read(db)) == {}
    assert slack.profile_links(db, slack.read(db))[0]["valid"] is False
    slack.change("unlink-profile", {"person_id": 10}, db, actor)
    assert not slack.read(db, "person-link:10")


def test_legacy_profile_link_does_not_acquire_account_capability_without_review(setup):
    from src.app.domain_events.email_limits import digest
    db, actor, _ = setup
    install(db)
    local(db, 1, "one@example.org")
    slack.put(db, "person-link:101", dict(install="original", member="U1", person_id=101,
              verified=True, email_digest=digest("one@example.org")))
    db.commit()
    assert slack.links(db, slack.read(db)) == {}


def test_person_scoped_preview_approval_and_legacy_status(setup, monkeypatch):
    db, admin, users = setup
    install(db)
    db.add(slack.User(id=99, first_name="Admin", email="admin@example.org", enabled=True, password="fixture"))
    db.add(slack.Person(id=21, first_name="One", email="one@example.org"))
    local(db, 2, "two@example.org")
    db.commit()
    monkeypatch.setattr(slack, "has", lambda _db, actor, perm: actor.id == 99 and perm == "integrations.manage")
    users.extend([member("U21", "one@example.org"), member("U2", "two@example.org")])
    assert slack.person_slack_status(21, db, admin)["state"] == "unlinked"
    match = slack.person_email_match(21, db, admin)["match"]
    assert match["person_id"] == 21 and match["member"] == "U21"
    db = reopen(db)
    wrong = slack.person_email_match(102, db, admin)["match"]
    db = reopen(db)
    with pytest.raises(HTTPException) as exc:
        slack.approve_person_email_match(21, slack.PersonEmailMatchApproval(proof=wrong["proof"]), db, admin)
    assert exc.value.status_code == 409
    db = reopen(db)
    assert slack.approve_person_email_match(21, slack.PersonEmailMatchApproval(proof=match["proof"]), db, admin) == {"linked": 1}
    db = reopen(db)
    assert slack.person_slack_status(21, db, admin)["state"] == "linked"
    assert slack.person_email_match(21, db, admin)["match"] is None
    assert not slack.read(db, "person-link:102")
    db.get(slack.Person, 21).email = "changed@example.org"
    slack.put(db, "link:2", dict(uid=2, install="original", member="U2", verified=True))
    db.commit()
    assert slack.person_slack_status(21, db, admin)["state"] == "review_needed"
    assert slack.person_slack_status(102, db, admin)["state"] == "linked"
    self_actor = SimpleNamespace(id=2, person_id=102, enabled=True)
    assert slack.person_slack_status(102, db, self_actor)["can_manage"] is False
    with pytest.raises(HTTPException) as exc:
        slack.person_slack_status(21, db, self_actor)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        slack.person_email_match(102, db, self_actor)
    assert exc.value.status_code == 403


def test_person_preview_checks_duplicate_email_and_reconnect(setup):
    db, admin, users = setup
    install(db, email=False)
    db.add_all([slack.Person(id=21, first_name="One", email="shared@example.org"),
                slack.Person(id=22, first_name="Two", email="SHARED@example.org")])
    db.commit()
    assert not slack.person_slack_status(21, db, admin)["email_matching"]
    assert slack.person_email_match(21, db, admin)["match"] is None
    install(db)
    users.append(member("U21", "shared@example.org"))
    assert slack.person_email_match(21, db, admin)["match"] is None


def test_person_approval_rechecks_admin_after_slack_io(setup, monkeypatch):
    db, admin, users = setup
    install(db)
    db.add(slack.User(id=99, first_name="Admin", email="admin@example.org", enabled=True, password="fixture"))
    db.add(slack.Person(id=21, first_name="One", email="one@example.org"))
    db.commit()
    monkeypatch.setattr(slack, "has", lambda _db, actor, perm: actor.id == 99 and perm == "integrations.manage")
    users.append(member("U21", "one@example.org"))
    match = slack.person_email_match(21, db, admin)["match"]
    db = reopen(db)
    bind = db.get_bind()
    def disable_admin(*_args):
        with Session(bind) as other:
            other.get(slack.User, 99).enabled = False
            other.commit()
        return iter(users)
    monkeypatch.setattr(slack, "slack_members", disable_admin)
    with pytest.raises(HTTPException) as exc:
        slack.approve_person_email_match(21, slack.PersonEmailMatchApproval(proof=match["proof"]), db, admin)
    assert exc.value.status_code == 403
    db = reopen(db)
    assert not slack.read(db, "person-link:21")
