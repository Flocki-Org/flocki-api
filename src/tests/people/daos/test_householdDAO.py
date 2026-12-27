from datetime import datetime

import pytest

from src.app.database import get_db, SessionLocal, Base
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from src.app.media.models.database import models as media_models

from src.app.people.models.database import models
# test_database.py
from src.app.people.daos.householdDAO import HouseholdDAO
from src.app.people.models.database.models import HouseholdImage

SQLALCHEMY_DATABASE_URL = "sqlite:///./test_db.db"
engine = create_engine(
    SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False}
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
models.Base.metadata.create_all(engine)

def override_get_db():
    try:
        db = TestingSessionLocal()
        yield db
    finally:
        db.close()


@pytest.fixture()
def test_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    try:
        Base.metadata.drop_all(bind=engine)
    except Exception as e:
        print("teardown of DB failed")
        print(e)

db = next(override_get_db())
householdDAO = HouseholdDAO(db)


def test_get_all_households_no_households(test_db):
    households_page = householdDAO.get_all_households()
    households = households_page.items
    len(households) == 0


def test_get_all_households_one_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    db.add(household)
    db.commit()
    households_page = householdDAO.get_all_households()
    households = households_page.items
    assert len(households) == 1


def test_get_all_households_many_households(test_db):
    household =  models.Household(
        leader_id=1,
        address_id=1,
    )
    household_2 =  models.Household(
        leader_id=1,
        address_id=1,
    )
    db.add(household)
    db.add(household_2)
    db.commit()
    households_page = householdDAO.get_all_households()
    households = households_page.items
    assert len(households) == 2


def test_get_household_by_id_one_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    db.add(household)
    db.commit()
    household = householdDAO.get_household_by_id(household.id)
    assert household is not None
    assert household.leader_id == 1
    assert household.address_id == 1


def test_get_household_by_id_no_household(test_db):
    household = householdDAO.get_household_by_id(99)
    assert household is None


def test_add_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    household = householdDAO.add_household(household)

    assert household is not None
    assert household.leader_id == 1
    assert household.address_id == 1

    household_queried = db.query(models.Household).filter(models.Household.id == household.id).first()
    assert household_queried is not None
    assert household_queried.leader_id == 1
    assert household_queried.address_id == 1


def test_add_household_image(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    household = householdDAO.add_household(household)

    image = media_models.MediaItem(
        address="test",
        description="test",
        store="local",
        created=datetime.now(),
    )
    db.add(image)
    db.commit()
    db.refresh(image)
    householdDAO.add_household_image(household, image)

    household_queried = db.query(models.Household).filter(models.Household.id == household.id).first()

    assert household_queried.household_images is not None
    assert len(household_queried.household_images) == 1
    assert household_queried.household_images[0].image.address == "test"
    assert household_queried.household_images[0].image.description == "test"


def test_add_person_to_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    household = householdDAO.add_household(household)

    person = models.Person(
        first_name="test",
        last_name="test")
    db.add(person)
    db.commit()
    db.refresh(person)
    householdDAO.add_person_to_household(household, person)

    household_queried = db.query(models.Household).filter(models.Household.id == household.id).first()

    assert household_queried.people is not None
    assert len(household_queried.people) == 1
    assert household_queried.people[0].first_name == "test"
    assert household_queried.people[0].last_name == "test"


def test_remove_person_from_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    db.add(household)
    db.commit()
    db.refresh(household)

    person = models.Person(
        first_name="test",
        last_name="test")
    db.add(person)
    db.commit()
    db.refresh(person)
    household.people.append(person)

    householdDAO.remove_person_from_household(household, person)

    household_queried = db.query(models.Household).filter(models.Household.id == household.id).first()

    assert household_queried.people is not None
    assert len(household_queried.people) == 0


def test_update_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    db.add(household)
    db.commit()
    db.refresh(household)

    image = media_models.MediaItem(
        address="test",
        description="test",
        store="local",
        created=datetime.now())

    db.add(image)
    db.commit()
    db.refresh(image)

    household_image = HouseholdImage(
        household=household,
        image=image,
        created=datetime.now(),
    )
    db.add(household_image)
    db.commit()

    new_image = media_models.MediaItem(
        address="new_test",
        description="new_test",
        store="local",
        created=datetime.now())

    db.add(new_image)
    db.commit()
    db.refresh(new_image)
    householdDAO.update_household(household, 2, 2, new_image)

    household_queried = db.query(models.Household).filter(models.Household.id == household.id).first()

    assert household_queried is not None
    assert household_queried.leader_id == 2
    assert household_queried.address_id == 2
    assert household_queried.household_images is not None
    assert len(household_queried.household_images) == 2
    assert household_queried.household_images[1].image.address == "new_test"


def test_get_people_not_in_household(test_db):
    household = models.Household(
        leader_id=1,
        address_id=1,
    )
    db.add(household)
    db.commit()
    db.refresh(household)

    person_in_household = models.Person(
        first_name="test",
        last_name="last_name")
    db.add(person_in_household)
    db.commit()
    db.refresh(person_in_household)
    household.people.append(person_in_household)
    db.commit()

    person_not_in_household_last_name_b = models.Person(
        first_name="test",
        last_name="b_last_name")

    person_not_in_household_last_name_c = models.Person(
        first_name="test",
        last_name="c_last_name")

    person_not_in_household_last_name_a = models.Person(
        first_name="test",
        last_name="a_last_name")

    db.add(person_not_in_household_last_name_b)
    db.add(person_not_in_household_last_name_c)
    db.add(person_not_in_household_last_name_a)
    db.commit()

    # method under test
    people = householdDAO.get_people_not_in_household(household.id)

    # assertions
    assert len(people) == 3
    #assert people are in the correct order
    assert people[0].first_name == "test"
    assert people[0].last_name == "a_last_name"
    assert people[1].first_name == "test"
    assert people[1].last_name == "b_last_name"
    assert people[2].first_name == "test"
    assert people[2].last_name == "c_last_name"


def test_household_filters_before_paging(test_db):
    from fastapi_pagination import Params

    with TestingSessionLocal() as session:
        dao = HouseholdDAO(session)
        session.add_all([models.Person(id=i, first_name=f"Name{i}", last_name="Smith",
                                       preferred_name="Sam" if i == 2 else None) for i in range(1, 7)])
        session.add(models.Address(id=1, city="Midrand"))
        session.flush()
        for i, size in enumerate([1, 2, 6], start=1):
            home = models.Household(id=i, leader_id=1, address_id=1, name=f"Family {i}")
            home.people = [session.get(models.Person, n) for n in range(1, size + 1)]
            session.add(home)
        session.commit()
        matches = dao.get_all_households(Params(page=2, size=1), search="sam SMITH")
        assert matches.total == 2 and matches.items[0].id == 3
        assert dao.get_all_households(search="Family 2").total == 1
        assert dao.get_all_households(search="Smith", member_count=2).total == 1
        assert dao.get_all_households(search="Smith", member_count=5).total == 1
        assert dao.get_all_households(search="%").total == 0
