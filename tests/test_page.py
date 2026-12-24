import pytest
from fastapi.testclient import TestClient

from repo_caretaker.api import create_app


@pytest.fixture
def client(conn, settings):
    with TestClient(create_app(settings)) as c:
        yield c


@pytest.mark.parametrize(
    ("path", "kind"),
    [("/", "text/html"), ("/page.js", "text/javascript"), ("/page.css", "text/css")],
)
def test_the_page_is_public_but_holds_nothing_secret(client, path, kind):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(kind)
    assert "script-src 'self'" in response.headers["content-security-policy"]


def test_drafts_need_the_token(client):
    assert client.get("/approvals").status_code == 401
    assert client.get("/approvals", headers={"Authorization": "Bearer admin"}).json() == []
