"""The Lobotomize button: TubeNews pushes a story to Lobotomy server to server.

It used to answer the browser with a redirect to Lobotomy's ``GET /save``
carrying ``?key=<push key>&url=<youtube link>``: the story text was thrown
away (Lobotomy then fetched a YouTube page), the key landed in browser history
and every access log on the way, and the reader was navigated off the feed.
The fetch also sent no CSRF token, so it never got past CSRFProtect at all.

These tests pin the replacement: the server reads the story from
``content/``, POSTs it to ``/api/push`` with the key in an Authorization
header, and answers the page with JSON only.
"""

import json
import logging
import os
import socket
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
from werkzeug.security import generate_password_hash

os.environ.setdefault("TUBENEWS_SECRET_KEY", "test-secret-key-for-testing-only-xx")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "web"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as web_app  # noqa: E402
from TubeNews import now_utc_iso  # noqa: E402

KEY = "lobo-push-key-SECRET-0123456789"
LOBO = "https://lobotomy.example.org"
VIDEO = "abcDEF12345"
START = 120


class FakeResponse:
    """Just enough of requests.Response for the route."""

    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def _public_dns(host, *_args, **_kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A logged-in user with Lobotomy configured, and one story on disk."""
    web_app.app.config["TESTING"] = True
    web_app.app.config["WTF_CSRF_ENABLED"] = False
    monkeypatch.setattr(web_app.limiter, "enabled", False)

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({
        "tubenews_key": "test-secret-key-for-testing-only-xx",
        "admin_users": [],
        "base_url": "https://news.example.com",
    }))
    monkeypatch.setattr(web_app, "CONFIG_FILE", config_file)

    users_root = tmp_path / "_users"
    users_root.mkdir()
    monkeypatch.setattr(web_app, "USERS_ROOT", users_root)
    uid = str(uuid.uuid4())
    (users_root / uid).mkdir()
    user_file = users_root / uid / "user.json"
    user_file.write_text(json.dumps({
        "name": "Reader",
        "email": "reader@test.com",
        "password_hash": generate_password_hash("readerpassword1"),
        "channels": {},
        "feed_token": "reader-token",
        "created_at": now_utc_iso(),
        "locked": False,
        "email_verified": True,
        "preferences": {"lobotomy_api_url": LOBO + "/", "lobotomy_api_key": KEY},
    }))

    content = tmp_path / "content"
    meeting = content / "Springfield_Council" / VIDEO
    meeting.mkdir(parents=True)
    (meeting / "metadata.json").write_text(json.dumps({
        "video_id": VIDEO, "video_title": "Regular Meeting 12/1", "status": "ok",
    }))
    (meeting / "01_Story.md").write_text(
        "# Council Approves Road Repairs\n"
        "*SPRINGFIELD, Ill. (TubeNews) —*\n"
        "**Source:** https://youtu.be/abcDEF12345?t=120\n"
        "\n"
        "The council voted 5-2 to repave Elm & Main.\n"
        "\n"
        "Work begins in March.\n"
        "\n"
        "---\n"
        "**Segment Start:** 120s\n"
        "**Topics:** roads\n"
    )
    monkeypatch.setattr(web_app, "STORAGE_ROOT", content)
    monkeypatch.setattr(web_app, "_channel_info_for_dir",
                        lambda d: {"channel_name": "Springfield City Council",
                                   "channel_id": "UC_spring"})
    monkeypatch.setattr(socket, "getaddrinfo", _public_dns)

    with web_app.app.test_client() as client:
        resp = client.post("/login", data={"email": "reader@test.com",
                                           "password": "readerpassword1"})
        assert resp.status_code in (200, 302)
        yield client, user_file, config_file


def _push(client, **body):
    body.setdefault("video_id", VIDEO)
    body.setdefault("start_seconds", START)
    return client.post("/api/lobotomy-push", json=body)


def test_story_is_posted_to_lobotomy_push_api(env):
    client, _, _ = env
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(201, {"ok": True, "duplicate": False})) as post:
        resp = _push(client)
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "duplicate": False}

    post.assert_called_once()
    args, kwargs = post.call_args
    assert args[0] == LOBO + "/api/push"
    assert kwargs["headers"] == {"Authorization": f"Bearer {KEY}"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == web_app._LOBOTOMY_PUSH_TIMEOUT
    payload = kwargs["json"]
    assert payload["title"] == "Council Approves Road Repairs"
    # The link back is the public article page, not the video.
    assert payload["url"] == f"https://news.example.com/article/{VIDEO}/{START}"
    assert payload["tags"] == ["springfield-city-council"]
    assert payload["author"] == "Springfield City Council"
    assert payload["source"] == "tubenews"


def test_payload_carries_the_story_text_not_just_a_link(env):
    client, _, _ = env
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(201, {"ok": True})) as post:
        _push(client)
    content = post.call_args.kwargs["json"]["content"]
    # Unescaped, one paragraph per line, with the dateline and both links.
    assert "The council voted 5-2 to repave Elm & Main." in content
    assert "Work begins in March." in content
    assert "&amp;" not in content and "<br>" not in content
    assert "SPRINGFIELD, Ill." in content
    assert f"https://youtu.be/{VIDEO}?t={START}" in content
    assert f"https://news.example.com/article/{VIDEO}/{START}" in content
    assert "Springfield City Council — Regular Meeting 12/1" in content
    # Footer metadata lines from the story file must not leak into the text.
    assert "Segment Start" not in content and "Topics:" not in content


def test_without_base_url_the_video_stands_in_for_the_link(env):
    client, _, config_file = env
    config_file.write_text(json.dumps({"tubenews_key": "x" * 32, "base_url": ""}))
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(201, {"ok": True})) as post:
        _push(client)
    payload = post.call_args.kwargs["json"]
    assert payload["url"] == f"https://youtu.be/{VIDEO}?t={START}"
    assert "TubeNews story:" not in payload["content"]


def test_duplicate_is_reported(env):
    client, _, _ = env
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(200, {"ok": True, "duplicate": True})):
        resp = _push(client)
    assert resp.get_json() == {"ok": True, "duplicate": True}


def test_key_never_reaches_the_browser_or_the_log(env, caplog):
    client, _, _ = env
    caplog.set_level(logging.DEBUG)
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(201, {"ok": True})):
        ok = _push(client)
    with patch.object(web_app.requests, "post",
                      side_effect=requests.ConnectionError(f"boom {LOBO}/api/push")):
        failed = _push(client)
    for resp in (ok, failed):
        text = resp.get_data(as_text=True)
        assert KEY not in text
        assert "redirect_url" not in text
        assert resp.status_code != 302
    assert KEY not in caplog.text


@pytest.mark.parametrize("status,needle", [
    (401, "rejected the API key"),
    (404, "No push API"),
    (501, "no push key"),
    (500, "HTTP 500"),
    (302, "HTTP 302"),
])
def test_lobotomy_errors_are_mapped_not_relayed(env, status, needle):
    client, _, _ = env
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(status, {"error": "internal detail xyz"})):
        resp = _push(client)
    assert resp.status_code == 502
    body = resp.get_json()
    assert needle in body["error"]
    assert "internal detail xyz" not in body["error"]


def test_timeout_and_connection_failure(env):
    client, _, _ = env
    with patch.object(web_app.requests, "post", side_effect=requests.Timeout()):
        resp = _push(client)
    assert resp.status_code == 504
    assert "Timeout" in resp.get_json()["error"]
    with patch.object(web_app.requests, "post", side_effect=requests.ConnectionError()):
        resp = _push(client)
    assert resp.status_code == 502
    assert "Could not reach" in resp.get_json()["error"]


def test_unknown_story_is_404_and_sends_nothing(env):
    client, _, _ = env
    with patch.object(web_app.requests, "post") as post:
        resp = _push(client, start_seconds=999)
    assert resp.status_code == 404
    post.assert_not_called()


@pytest.mark.parametrize("body", [
    {"video_id": "", "start_seconds": 120},
    {"video_id": "../etc", "start_seconds": 120},
    {"video_id": VIDEO, "start_seconds": "soon"},
    {"video_id": VIDEO},
])
def test_bad_request_sends_nothing(env, body):
    client, _, _ = env
    with patch.object(web_app.requests, "post") as post:
        resp = client.post("/api/lobotomy-push", json=body)
    assert resp.status_code == 400
    post.assert_not_called()


def _set_lobotomy_url(user_file, url):
    data = json.loads(user_file.read_text())
    data["preferences"]["lobotomy_api_url"] = url
    user_file.write_text(json.dumps(data))


@pytest.mark.parametrize("url", [
    "ftp://lobotomy.example.org",
    "https://user:pw@lobotomy.example.org",
    "https://lobotomy.example.org/?key=1",
    "lobotomy.example.org",
])
def test_malformed_lobotomy_url_is_refused(env, url):
    client, user_file, _ = env
    _set_lobotomy_url(user_file, url)
    with patch.object(web_app.requests, "post") as post:
        resp = _push(client)
    assert resp.status_code == 400
    post.assert_not_called()


@pytest.mark.parametrize("addr", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"])
def test_private_addresses_are_refused(env, monkeypatch, addr):
    """Any registered user picks this URL, and the server makes the request."""
    client, _, _ = env
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(family, socket.SOCK_STREAM, 6, "", (addr, 0))])
    with patch.object(web_app.requests, "post") as post:
        resp = _push(client)
    assert resp.status_code == 400
    assert "public address" in resp.get_json()["error"]
    post.assert_not_called()


def test_private_addresses_allowed_by_config(env, monkeypatch):
    client, _, config_file = env
    cfg = json.loads(config_file.read_text())
    cfg["lobotomy_allow_private_hosts"] = True
    config_file.write_text(json.dumps(cfg))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0))])
    with patch.object(web_app.requests, "post",
                      return_value=FakeResponse(201, {"ok": True})) as post:
        resp = _push(client)
    assert resp.status_code == 200
    post.assert_called_once()


def test_unconfigured_account_is_refused(env):
    client, user_file, _ = env
    data = json.loads(user_file.read_text())
    data["preferences"] = {}
    user_file.write_text(json.dumps(data))
    with patch.object(web_app.requests, "post") as post:
        resp = _push(client)
    assert resp.status_code == 400
    post.assert_not_called()


def test_requires_login(env):
    client, _, _ = env
    client.post("/logout")
    with patch.object(web_app.requests, "post") as post:
        resp = _push(client)
    assert resp.status_code in (302, 401)
    post.assert_not_called()


def test_csrf_is_enforced_and_the_page_sends_the_token(env):
    """The old fetch sent no token, so with CSRF on it could never succeed."""
    client, _, _ = env
    web_app.app.config["WTF_CSRF_ENABLED"] = True
    try:
        with patch.object(web_app.requests, "post") as post:
            resp = _push(client)
        assert resp.status_code == 400
        post.assert_not_called()
    finally:
        web_app.app.config["WTF_CSRF_ENABLED"] = False
    template = (Path(web_app.__file__).parent / "templates" / "feed.html").read_text()
    start = template.index("function attachLobotomizeBtn")
    block = template[start:template.index("function attachReadBtn", start)]
    assert "'X-CSRFToken': csrfToken" in block
    assert "location" not in block  # never navigates the reader away
    assert "video_id" in block and "start_seconds" in block


def test_article_page_still_renders_after_lookup_refactor(env):
    client, _, _ = env
    resp = client.get(f"/article/{VIDEO}/{START}")
    assert resp.status_code == 200
    assert "Council Approves Road Repairs" in resp.get_data(as_text=True)
