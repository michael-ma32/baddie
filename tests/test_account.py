import argparse
from datetime import date

import anthropic
import httpx2
import pytest

from baddie import account, applications, cli, db, scheduler, scorer, tailor

CONFIG = {"models": {"screen": "claude-haiku-5-5"}, "budget": {"monthly_limit_usd": 20},
          "search": {"min_score_to_show": 60}}
EMPTY = "Your credit balance is too low to access the Anthropic API."


def api_error(status: int, kind: str, message: str) -> anthropic.APIStatusError:
    classes = {400: anthropic.BadRequestError, 401: anthropic.AuthenticationError, 500: anthropic.InternalServerError}
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://example.com"))
    return classes.get(status, anthropic.APIStatusError)(
        message, response=response, body={"error": {"type": kind, "message": message}})


class Client:
    """Stands in for the SDK client. Raises the given error on every call."""

    def __init__(self, error):
        self.error, self.messages, self.beta = error, self, self

    def create(self, **kwargs):
        raise self.error


@pytest.mark.parametrize("status,kind,message,expected", [
    (400, "invalid_request_error", EMPTY, "out of Anthropic credits"),
    (402, "billing_error", EMPTY, "out of Anthropic credits"),
    (402, "billing_error", "Payment failed", "billing problem"),
    (401, "authentication_error", "invalid x-api-key", "API key"),
    (400, "invalid_request_error", "max_tokens: too large", None),
    (500, "api_error", "Internal error", None),
])
def test_account_errors_are_told_apart(status, kind, message, expected):
    problem = scorer.account_error(api_error(status, kind, message))
    assert problem is None if expected is None else expected in problem.title


def test_scoring_and_drafting_stop_instead_of_continuing(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "test.db")
    client = Client(api_error(400, "invalid_request_error", EMPTY))
    monkeypatch.setattr(scorer.anthropic, "Anthropic", lambda **kwargs: client)
    job = {"id": "1", "company": "A", "title": "B", "location": "NYC", "description": "d"}
    with pytest.raises(scorer.AccountError):
        scorer.score_rows(conn, [job], "jobs", "profile", "claude-haiku-5-5", 20, "")
    with pytest.raises(scorer.AccountError):
        tailor.request_json(conn, client, "claude-opus-5-5", 20, "s", "c", {}, "low", 100)


def test_check_ignores_other_failures_and_requires_a_key(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "test.db")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    client = Client(api_error(500, "api_error", "Internal error"))
    monkeypatch.setattr(account.anthropic, "Anthropic", lambda **kwargs: client)
    account.check(conn, "claude-haiku-5-5", 20)
    client.error = api_error(401, "authentication_error", "invalid x-api-key")
    with pytest.raises(scorer.AccountError):
        account.check(conn, "claude-haiku-5-5", 20)
    account.check(conn, "claude-haiku-5-5", 0)  # Over budget, so no call is made.
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(scorer.AccountError, match="no Anthropic API key"):
        account.check(conn, "claude-haiku-5-5", 20)


def test_notice_is_once_a_day_per_problem(tmp_path):
    path, credits = tmp_path / "notice.txt", scorer.AccountError("Out of credits", "Add some.")
    assert account.first_notice_today(path, credits, date(2026, 12, 1))
    assert not account.first_notice_today(path, credits, date(2026, 12, 1))
    assert account.first_notice_today(path, credits, date(2026, 12, 2))
    assert account.first_notice_today(path, scorer.AccountError("Bad key", "Fix it."), date(2026, 12, 2))
    account.clear_notice(path)
    assert account.first_notice_today(path, credits, date(2026, 12, 2))


def test_unfinished_package_is_removed_and_not_recorded(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "test.db")
    job = {"id": "ashby:a:1", "company": "Acme", "title": "Engineer"}
    kept = tmp_path / "acme-engineer"
    kept.mkdir()

    def cut_off(conn, config, client, job, resumes, vocab, track, folder, facts):
        folder.mkdir()
        (folder / "Resume.pdf").write_text("x")
        raise scorer.AccountError("Out of credits", "Add some.")

    monkeypatch.setattr(applications, "build_package", cut_off)
    with pytest.raises(scorer.AccountError):
        applications.prepare(conn, {}, None, job, {}, set(), "backend", tmp_path, {})
    assert kept.exists() and not (tmp_path / "acme-engineer-2").exists()
    assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0


@pytest.fixture
def auto(tmp_path, monkeypatch):
    """Runs the scheduled command in a scratch folder. Returns a function and what it scanned and notified."""
    for name in ("LOCK_PATH", "LAST_RUN_PATH", "ACCOUNT_NOTICE_PATH", "LOGS_PATH"):
        monkeypatch.setattr(cli, name, tmp_path / name)
    monkeypatch.setattr(cli, "DAILY_PATH", tmp_path / "daily")
    seen = {"scans": 0, "notes": [], "conn": db.connect(tmp_path / "test.db")}
    monkeypatch.setattr(scheduler, "notify", lambda *note: seen["notes"].append(note))
    monkeypatch.setattr(cli, "cmd_scan", lambda *args: seen.update(scans=seen["scans"] + 1))
    for name in ("cmd_score", "cmd_prepare", "cmd_leads"):
        monkeypatch.setattr(cli, name, lambda *args: None)
    monkeypatch.setattr(account, "check", lambda *args: None)
    return lambda: cli.cmd_auto(seen["conn"], CONFIG, argparse.Namespace(scheduled=True, limit=5)), seen


def out_of_credits(*args):
    raise scorer.AccountError("Out of credits", "Add some.")


def test_auto_stops_before_scanning_and_runs_again_once_fixed(auto, monkeypatch):
    run, seen = auto
    monkeypatch.setattr(account, "check", out_of_credits)
    for _ in range(2):
        with pytest.raises(SystemExit) as stopped:
            run()
        assert stopped.value.code == 1
    assert seen["scans"] == 0 and seen["notes"] == [("Out of credits", "Add some.")]
    assert not cli.LAST_RUN_PATH.exists()
    monkeypatch.setattr(account, "check", lambda *args: None)
    run()
    assert seen["scans"] == 1 and cli.LAST_RUN_PATH.exists() and not cli.ACCOUNT_NOTICE_PATH.exists()


def test_auto_stopped_partway_says_what_is_ready_and_is_retried(auto, monkeypatch):
    run, seen = auto

    def prepare_one(conn, *args):
        applications.record(conn, "ashby:a:1", "ready", "acme", [])

    monkeypatch.setattr(cli, "cmd_prepare", prepare_one)
    monkeypatch.setattr(cli, "cmd_leads", out_of_credits)
    monkeypatch.setattr(cli, "save_daily_list", lambda conn: None)
    with pytest.raises(SystemExit):
        run()
    assert "1 applications" in seen["notes"][0][1] and not cli.LAST_RUN_PATH.exists()
