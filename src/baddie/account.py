"""Detects when the Anthropic account cannot make calls at all, so a run stops instead of failing at every step."""

import os
from datetime import date
from pathlib import Path

import anthropic

from .db import now
from .scorer import AccountError, account_error, cost_of, spent

CHECK_MAX_TOKENS = 16


def check(conn, model: str, limit_usd: float) -> None:
    """Makes one tiny call and raises AccountError if the account cannot make calls. Records its cost.
    Any other failure, such as a network problem, is left for the run itself to handle."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise AccountError("BADDIE has no Anthropic API key", "Add ANTHROPIC_API_KEY to the .env file.")
    if spent(conn) >= limit_usd:
        return  # The run makes no calls past its own budget either.
    try:
        response = anthropic.Anthropic(timeout=60.0, max_retries=2).messages.create(
            model=model, max_tokens=CHECK_MAX_TOKENS, output_config={"effort": "low"},
            messages=[{"role": "user", "content": "Reply OK."}])
    except anthropic.APIStatusError as error:
        if problem := account_error(error):
            raise problem from error
        return
    except anthropic.APIConnectionError:
        return
    usage = response.usage
    conn.execute("INSERT INTO usage VALUES (?, ?, ?, ?, ?)",
                 (now(), model, usage.input_tokens, usage.output_tokens,
                  cost_of(model, usage.input_tokens, usage.output_tokens)))
    conn.commit()


def first_notice_today(path: Path, problem: AccountError, today: date | None = None) -> bool:
    """True once a day for each problem, so signing in again does not repeat the notification."""
    notice = f"{today or date.today()} {problem.title}"
    if path.exists() and path.read_text(encoding="utf-8") == notice:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(notice, encoding="utf-8")
    return True


def clear_notice(path: Path) -> None:
    path.unlink(missing_ok=True)
