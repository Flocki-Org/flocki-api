from typing import Optional

from pydantic import BaseModel, ConfigDict, Field
from src.app.people.models.people import BasicViewPerson
from src.app.users.models.user import DisplayUser


# move to env var
class Login(BaseModel):
    username: str
    password: str

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "username": "joe@test.com",
                "password": "password"
            }
        }
    )


class DisplayLogin(BaseModel):
    username: str

    model_config = ConfigDict(from_attributes=True)


class Token(BaseModel):
    access_token: str
    token_type: str


class TokenData(BaseModel):
    username: Optional[str] = None
    user_id: Optional[int] = None
    person_id: Optional[int] = None
    session_id: Optional[str] = None


class AuthResponse(BaseModel):
    access_token: str
    token_type: str
    user: DisplayUser
    person: Optional[BasicViewPerson] = None


class BrowserAuthResponse(AuthResponse):
    refresh_token: str


class BrowserRefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=32, max_length=128)


class BrowserRefreshResponse(Token):
    refresh_token: str
