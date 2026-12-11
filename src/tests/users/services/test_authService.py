from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.people.daos.peopleDAO import PeopleDAO
from src.app.people.factories.peopleFactory import PeopleFactory
from src.app.people.models.database.models import Person
from src.app.users.daos.userDAO import UserDAO
from src.app.users.factories.userFactory import UserFactory
from src.app.users.models.database.models import User
from src.app.users.services.TokenUtil import TokenUtil
from src.app.users.services.authService import AuthService, InvalidAuthCredentials, InvalidPasswordException, NoUserException
from src.app.users.services.passwordUtil import PasswordUtil


@pytest.fixture
def account():
    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        passwords = PasswordUtil()
        person = Person(first_name="Joe", last_name="Soap")
        db.add(person)
        db.flush()
        user = User(first_name="Joe", last_name="Soap", email="joe@example.com", password=passwords.hash_pwd("private-test-password"),
                    person_id=person.id)
        db.add(user)
        db.commit()
        yield AuthService(UserDAO(db), TokenUtil(), passwords, PeopleDAO(db), UserFactory(passwords), PeopleFactory()), user, person
    engine.dispose()


def test_login_uses_account_subject_and_rechecks_renamed_account(account):
    service, user, person = account
    login = service.login_web("JOE@example.com", "private-test-password")
    assert login.person.id == person.id
    assert login.user.id == user.id
    claims = service.token_util.decode_token(login.access_token)
    assert claims["sub"] == str(user.id)
    user.email = "renamed@example.com"
    service.user_DAO.db.commit()
    actor = service.get_current_user(login.access_token)
    assert (actor.username, actor.user_id, actor.person_id, actor.session_id) == (user.email, user.id, person.id, claims["sid"])


def test_both_login_paths_have_a_revocable_server_side_session(account):
    service, user, _ = account
    direct = service.login_basic_auth(user.email, "private-test-password")
    provider = service.login(user.email)
    for result in (direct, provider):
        assert service.get_current_user(result.access_token).user_id == user.id
    service.sessions.revoke_all(user.id)
    service.user_DAO.db.commit()
    for result in (direct, provider):
        with pytest.raises(InvalidAuthCredentials):
            service.get_current_user(result.access_token)


def test_unknown_bad_password_and_disabled_emit_same_credential_error(account):
    service, user, _ = account
    for address in ("missing@example.com", user.email):
        with pytest.raises(InvalidPasswordException, match="Invalid username or password"):
            service.login_web(address, "bad-password")
    login = service.login_web(user.email, "private-test-password")
    user.enabled = False
    service.user_DAO.db.commit()
    with pytest.raises(InvalidPasswordException, match="Invalid username or password"):
        service.login_web(user.email, "private-test-password")
    with pytest.raises(NoUserException):
        service.login(user.email)
    with pytest.raises(InvalidAuthCredentials):
        service.get_current_user(login.access_token)


def test_archiving_linked_person_invalidates_existing_access(account):
    service, user, person = account
    login = service.login_web(user.email, "private-test-password")
    person.archived_at = datetime.now()
    service.user_DAO.db.commit()
    with pytest.raises(InvalidAuthCredentials):
        service.get_current_user(login.access_token)
