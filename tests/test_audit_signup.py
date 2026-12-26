"""Route-level signup checks using synthetic SMTP and a disposable store."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import MagicMock

import pytest
from test_auth import _finish_signup, _signup_ack, _signup_post, _token_from_verify_link
from test_auth import signup_env as signup_env

from localci.auth_mailer import SmtpSignupMailer
from localci.auth_signup import signup_allowed


@pytest.mark.parametrize(
    "value",
    [
        "a@other.example.com,b@example.com",
        "A <b@example.com>",
        "a@@example.com",
        "a;b@example.com",
        "a\r\n@example.com",
        "a@example.com\t",
        "a..b@example.com",
        "a@-bad.example.com",
        "a@example..com",
        "a@example.com.",
        "a@exam_ple.com",
        "a@sub.example.com",
        "a@example.net",
        "a" * 65 + "@example.com",
    ],
)
def test_strict_mailbox(value):
    assert not signup_allowed(value, ("@example.com",))
    if value not in ("a@sub.example.com", "a@example.net"):
        assert not signup_allowed(value, (value,))


def test_single_envelope_and_account(signup_env, monkeypatch):
    http, _, _ = signup_env
    service = http.app.state.auth
    smtp = MagicMock()
    monkeypatch.setattr("smtplib.SMTP", smtp)
    service.mailer = SmtpSignupMailer.from_config(
        replace(service.config, smtp_starttls=False, smtp_port=587, smtp_username="")
    )
    for value in ("a@other.example.com", "a@other.example.com,b@example.com"):
        _signup_ack(_signup_post(http, value))
    smtp.assert_not_called()
    _signup_ack(_signup_post(http, "B+Tag@Example.COM"))
    send = smtp.return_value.__enter__.return_value.send_message
    send.assert_called_once()
    email = send.call_args.args[0]
    assert send.call_args.kwargs["to_addrs"] == ["b+tag@example.com"]
    assert str(email["To"]) == "b+tag@example.com"
    link = next(line for line in email.get_content().splitlines() if line.startswith("https://"))
    _finish_signup(http, _token_from_verify_link(link), "fixture-only-password")
    assert service.store.user_by_email("b+tag@example.com")


def test_ineligible_attempts_leave_all_slots(signup_env):
    http, _, mailer = signup_env
    for i in range(5):
        _signup_ack(_signup_post(http, f"user{i}@sub.example.com"))
    for i in range(6):
        _signup_ack(_signup_post(http, f"user{i}@example.com"))
    assert len(mailer.sent) == 5


def test_last_slot(signup_env, monkeypatch):
    http, _, mailer = signup_env
    for i in range(4):
        _signup_ack(_signup_post(http, f"user{i}@example.com"))
    entered, release = Event(), Event()

    def deliver(message):
        mailer.sent.append(message)
        if len(mailer.sent) == 5:
            entered.set()
            assert release.wait(10)

    monkeypatch.setattr(mailer, "send_verification", deliver)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(_signup_post, http, "first@example.com")
        try:
            assert entered.wait(10)
            _signup_ack(_signup_post(http, "second@example.com"))
        finally:
            release.set()
        _signup_ack(first.result())
    assert len(mailer.sent) == 5


def test_failure_release_and_expiry(signup_env, monkeypatch):
    http, _, mailer = signup_env
    service = http.app.state.auth
    service.config = replace(
        service.config,
        max_login_failures=2,
        login_lockout_seconds=10,
        signup_max_per_window=1,
        signup_window_seconds=20,
    )
    clock = MagicMock()
    clock.time.return_value = 100
    monkeypatch.setattr("localci.auth_store.time", clock)
    monkeypatch.setattr("localci.auth_maintenance.time", clock)
    fail = MagicMock(side_effect=OSError())
    with monkeypatch.context() as patch:
        patch.setattr(mailer, "send_verification", fail)
        for _ in range(3):
            _signup_ack(_signup_post(http, "a@example.com"))
        assert fail.call_count == 2
    _signup_ack(_signup_post(http, "b@example.com"))
    _signup_ack(_signup_post(http, "c@example.com"))
    assert len(mailer.sent) == 1
    clock.time.return_value += 20
    _signup_ack(_signup_post(http, "a@example.com"))
    assert len(mailer.sent) == 2


def test_abandoned_reservation_and_late_completion(signup_env, monkeypatch):
    http, controller, mailer = signup_env
    service = http.app.state.auth
    config = service.config = replace(service.config, signup_max_per_window=1)
    clock = MagicMock()
    clock.time.return_value = 100
    monkeypatch.setattr("localci.auth_store.time", clock)
    monkeypatch.setattr("localci.auth_maintenance.time", clock)
    address = "user@example.com"
    stale = service.store.reserve_signup(address, config, eligible=True)
    assert stale
    _signup_ack(_signup_post(http, address))
    _signup_ack(_signup_post(http, "other@example.com"))
    assert not mailer.sent
    clock.time.return_value += config.signup_window_seconds
    _signup_ack(_signup_post(http, address))
    service.store.finish_signup_delivery(address, stale, config, sent=True)
    _signup_ack(_signup_post(http, address))
    assert len(mailer.sent) == 1
    assert controller.store.rows("SELECT failures FROM auth_login_attempts") == [{"failures": 1}]
    link = mailer.sent[0].link
    assert http.get("/auth/signup/verify?token=" + _token_from_verify_link(link)).status_code == 200


def test_reopen_populated_store(signup_env):
    from localci.store import Store

    http, controller, _ = signup_env
    _signup_ack(_signup_post(http, "user@example.com"))
    store = controller.store
    before = store.rows("SELECT * FROM auth_pending_signups")
    assert before
    store.execute("DROP TABLE auth_signup_attempts")
    for _ in range(2):
        reopened = Store(store.path)
        try:
            assert reopened.rows("SELECT * FROM auth_pending_signups") == before
            assert not reopened.rows("SELECT * FROM auth_signup_attempts")
        finally:
            reopened.close()


def test_exact_rule_and_duplicate_fields(signup_env):
    http, _, mailer = signup_env
    service = http.app.state.auth
    service.config = replace(service.config, signup_allowlist=("User@example.com",))
    _signup_ack(_signup_post(http, ["other@example.com", "user@example.com"]))
    _signup_ack(_signup_post(http, "other@example.com"))
    _signup_ack(_signup_post(http, "user@example.com"))
    assert [message.to for message in mailer.sent] == ["user@example.com"]


def test_signup_lock_survives_counter_eviction(signup_env, monkeypatch):
    from localci.auth_maintenance import prune_auth_tables

    http, controller, mailer = signup_env
    monkeypatch.setattr("localci.auth_maintenance.LOGIN_ATTEMPTS_ROW_CAP", 2)
    monkeypatch.setenv("MYCI_LOGIN_MAX_FAILURES", "2")
    service = http.app.state.auth
    service.config = replace(service.config, max_login_failures=2)
    for _ in range(2):
        _signup_ack(_signup_post(http, "locked@example.com"))
    assert len(mailer.sent) == 2
    for i in range(5):
        _signup_ack(_signup_post(http, f"noise{i}@example.org"))
    prune_auth_tables(controller.store)
    _signup_ack(_signup_post(http, "locked@example.com"))
    assert len(mailer.sent) == 2
    _signup_ack(_signup_post(http, "fresh@example.com"))
    assert len(mailer.sent) == 3


@pytest.mark.parametrize(
    "address", ["old@example.org", "other@example.org,user@example.com", "ü@example.com"]
)
def test_legacy_signup_link_rechecked_at_both_routes(signup_env, address):
    import time

    from localci.auth_session import SIGNUP_CSRF_COOKIE
    from localci.auth_tokens import hash_signup_token, new_signup_token

    http, controller, _ = signup_env
    token = new_signup_token()
    now = time.time()
    controller.store.execute(
        "INSERT INTO auth_pending_signups(email,token_hash,created,expires_at,used) VALUES(?,?,?,?,0)",
        (address, hash_signup_token(token), now, now + 600),
    )
    route = "/auth/signup/verify"
    assert http.get(route, params={"token": token}).status_code == 400
    http.cookies.set(SIGNUP_CSRF_COOKIE, "fixture")
    response = http.post(
        route,
        data=dict(
            token=token, csrf_token="fixture", password="fixture-only", password_confirm="fixture-only"
        ),
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert not controller.store.rows("SELECT id FROM auth_users")
