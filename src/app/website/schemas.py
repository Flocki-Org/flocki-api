from datetime import date
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveInt,
    StrictBool,
    TypeAdapter,
    model_validator,
)

Short = Annotated[str, Field(max_length=180)]
Colour = Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
Slug = Literal[
    "home", "visit", "about", "beliefs", "leadership", "ministries", "events", "sermons", "giving", "contact"
]


class Content(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_max_length=10000)


class Page(Content):
    slug: Slug
    label: Short = Field(min_length=1)
    enabled: bool = False
    show_in_menu: StrictBool | None = None
    heading: Short = ""
    body: str = ""
    image: PositiveInt | None = None
    alt: Short = ""
    button: Short = ""
    link: HttpUrl | None = None


class Listing(Content):
    source: PositiveInt
    kind: Literal["services"]
    title: Short = Field(min_length=1)
    details: str = ""
    link: HttpUrl | None = None
    image: PositiveInt | None = None


class Message(Content):
    source: PositiveInt
    title: Short = Field(min_length=1)
    speaker: Short = ""
    passage: Short = ""
    series: Short = ""
    summary: str = ""
    video: HttpUrl | None = None
    day: date | None = None


class Site(Content):
    mode: Literal["disabled", "external", "hosted"] = "disabled"
    external: HttpUrl | None = None
    name: Short
    description: Short = ""
    theme: Literal["Grace", "Foundation", "Gather"] = "Grace"
    layout: Literal["single", "pages"] | None = None
    hero_style: Literal["panoramic", "theme"] | None = None
    primary: Colour = "#193550"
    accent: Colour = "#d8eaff"
    font: Literal[
        "Theme", "Manrope", "DM Sans", "Newsreader", "Plus Jakarta Sans", "Georgia", "Arial", "Verdana"
    ] = "Theme"
    lockup: bool = False
    logo: PositiveInt | None = None
    address: Short = ""
    email: Short = Field(default="", pattern=r"^([^@\s]+@[^@\s]+)?$")
    phone: Short = Field(default="", pattern=r"^[0-9 +().-]*$")
    social: list[HttpUrl] = Field(default_factory=list, max_length=6)
    pages: list[Page] = Field(min_length=1, max_length=10)
    event_window_months: int = Field(default=1, ge=1, le=12)
    listings: list[Listing] = Field(default_factory=list, max_length=100)
    messages: list[Message] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def unique(self):
        if self.pages[0].slug != "home" or not self.pages[0].enabled:
            raise ValueError("Home must be first and visible")
        for keys in (
            [p.slug for p in self.pages],
            [s.source for s in self.messages],
            [e.source for e in self.listings],
        ):
            if len(keys) != len(set(keys)):
                raise ValueError("Duplicate website entry")
        return self


def initial_site(church):
    names = [
        "Home",
        "Visit",
        "About",
        "Beliefs",
        "Leadership",
        "Ministries",
        "Events",
        "Sermons",
        "Giving",
        "Contact",
    ]
    pages = [Page(slug=n.lower(), label=n, enabled=n in ("Home", "Visit", "Events", "Contact")) for n in names]
    pages[0].body = (church.description or "")[:10000]
    address = church.address
    location = (
        ", ".join(
            filter(
                None,
                [
                    " ".join(filter(None, [address.street_number, address.street])),
                    address.suburb,
                    address.city,
                ],
            )
        )
        if address
        else ""
    )
    try:
        url = TypeAdapter(HttpUrl).validate_python(church.website)
    except ValueError:
        url = None
    site = Site(
        name=(church.name or "")[:180],
        external=url,
        mode="external" if url else "disabled",
        address=location[:180],
        pages=pages,
    )
    return site.model_dump(mode="json")
