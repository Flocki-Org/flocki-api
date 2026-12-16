from main import app


def test_swagger_sends_bearer_for_protected_church_reads_only():
    paths = app.openapi()["paths"]
    security = paths["/church"]["put"]["security"]
    assert security == [{"OAuth2PasswordBearer": []}]
    for path in ("/church", "/church/identity"):
        assert paths[path]["get"]["security"] == security
    assert not paths["/church/logo"]["get"].get("security")
