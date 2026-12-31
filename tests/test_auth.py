from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from catgirl.main import create_app


def make_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "data"))


def test_frontend_html_is_never_reused_from_webview_cache(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        response = client.get("/?startup=cache-test")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "no-store, no-cache, must-revalidate"
        assert response.headers["pragma"] == "no-cache"
        assert response.headers["expires"] == "0"


def test_first_run_setup_locks_management_api_and_login_restores_access(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        assert client.get("/api/auth/status").json() == {
            "setup_required": True,
            "authenticated": False,
            "username": "",
        }
        locked = client.get("/api/overview")
        assert locked.status_code == 428
        assert locked.json()["detail"] == "请先创建管理员账号"

        setup = client.post(
            "/api/auth/setup",
            json={"username": "管理员", "password": "correct-horse-battery"},
        )
        assert setup.status_code == 201, setup.text
        assert setup.json() == {
            "setup_required": False,
            "authenticated": True,
            "username": "管理员",
        }
        assert client.get("/api/overview").status_code == 200
        assert client.post(
            "/api/auth/setup",
            json={"username": "other", "password": "another-password"},
        ).status_code == 409

        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/overview").status_code == 401
        assert client.get("/health").status_code == 200

        wrong = client.post(
            "/api/auth/login",
            json={"username": "管理员", "password": "wrong-password"},
        )
        assert wrong.status_code == 401
        assert client.get("/api/overview").status_code == 401

        login = client.post(
            "/api/auth/login",
            json={"username": "管理员", "password": "correct-horse-battery"},
        )
        assert login.status_code == 200, login.text
        assert login.json()["authenticated"] is True
        assert client.get("/api/overview").status_code == 200


def test_auth_validates_credentials(tmp_path: Path) -> None:
    with make_client(tmp_path) as client:
        assert client.post(
            "/api/auth/setup",
            json={"username": "", "password": "long-enough-password"},
        ).status_code == 422
        assert client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "short"},
        ).status_code == 422


@pytest.mark.parametrize("name", ["", "新管理员"])
def test_local_reset_preserves_data_and_revokes_sessions(tmp_path, monkeypatch, name):
    from catgirl.auth import reset_password
    from catgirl.database import Conversation

    data = tmp_path / "data"
    old = {"username": "admin", "password": "previous-password"}
    with make_client(tmp_path) as client:
        assert client.post("/api/auth/setup", json=old).status_code == 201
        first_session = dict(client.cookies)
        assert client.post("/api/auth/login", json=old).status_code == 200
        database = client.app.state.auth_manager.database
        with database.session_factory.begin() as session:
            session.add(Conversation(id="keep", title="原有对话"))
        key = (data / "secret.key").read_bytes()
        monkeypatch.setattr("builtins.input", lambda _: name)
        monkeypatch.setattr("getpass.getpass", lambda _: "new-password")
        assert reset_password(database.path) == 0
        assert client.get("/api/overview").status_code == 401
        client.cookies.clear()
        client.cookies.update(first_session)
        assert client.get("/api/overview").status_code == 401
        assert client.post("/api/auth/login", json=old).status_code == 401
        new = {"username": name or "admin", "password": "new-password"}
        assert client.post("/api/auth/login", json=new).status_code == 200
        assert (data / "secret.key").read_bytes() == key
        with database.session_factory() as session:
            assert session.get(Conversation, "keep").title == "原有对话"


def test_local_reset_refuses_missing_account_and_invalid_inputs(tmp_path, monkeypatch, capsys):
    from catgirl.auth import reset_password

    path = tmp_path / "data" / "catgirl.db"
    assert reset_password(path) == 1
    assert not path.exists()
    with make_client(tmp_path) as client:
        assert reset_password(path) == 1
        old = {"username": "admin", "password": "previous-password"}
        assert client.post("/api/auth/setup", json=old).status_code == 201
        for name, password, confirm in [("other", "wrong-pass", "different"), ("", "short", "short"),
                                        ("a" * 81, "wrong-pass", "wrong-pass")]:
            answers = iter([password, confirm])
            monkeypatch.setattr("builtins.input", lambda _: name)
            monkeypatch.setattr("getpass.getpass", lambda _: next(answers))
            assert reset_password(path) == 1
            assert password not in capsys.readouterr().out
            assert client.get("/api/auth/status").json()["authenticated"]
            assert client.post("/api/auth/login", json=old).status_code == 200
