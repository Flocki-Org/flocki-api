from io import BytesIO

import pytest
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError

from src.app.users.routers.profile import MAX_UPLOAD, ProfileDetails, prepare_avatar


def test_profile_payload_accepts_only_self_service_fields():
    fields = dict(first_name=" Ada ", last_name="Lovelace", mobile_number=" +27 082 123 4567 ")
    details = ProfileDetails(**fields)
    assert details.first_name == "Ada"
    assert details.mobile_number == "+27 082 123 4567"
    for forbidden in ("email", "person_id", "user_id", "roles", "enabled"):
        with pytest.raises(ValidationError):
            ProfileDetails(**fields, **{forbidden: "value"})
    with pytest.raises(ValidationError):
        ProfileDetails(first_name=" ", last_name="Lovelace")
    with pytest.raises(ValidationError):
        ProfileDetails(first_name="Ada", last_name="Lovelace", mobile_number="invalid")


def test_avatar_is_reencoded_and_bounded():
    png = BytesIO()
    Image.new("RGBA", (800, 600), color=(42, 90, 100, 128)).save(png, format="PNG")
    with Image.open(BytesIO(prepare_avatar(png.getvalue()))) as output:
        assert output.format == "JPEG"
        assert output.size == (384, 288)
        assert output.mode == "RGB"
        assert "exif" not in output.info


@pytest.mark.parametrize(("body", "status"), [(b"<svg/>", 422), (b"x" * (MAX_UPLOAD + 1), 413)])
def test_bad_photo_is_rejected(body, status):
    with pytest.raises(HTTPException) as exc:
        prepare_avatar(body)
    assert exc.value.status_code == status
