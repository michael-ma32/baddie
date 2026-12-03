"""Fills an application in a visible browser. It never clicks Submit or touches a CAPTCHA."""

import re
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from .answers import PLACEHOLDER_REASON, has_placeholder

STEP_TIMEOUT_MS = 5000
PAGE_TIMEOUT_MS = 45000
SUBMISSION = re.compile(r"ApiSubmit|/submit|/applications?(?:[/?]|$)|/apply(?:[/?]|$)", re.I)


def apply_url(job_id: str, url: str) -> str:
    ats, slug, posting_id = job_id.split(":", 2)
    if ats == "greenhouse":
        return f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={posting_id}"
    if ats == "ashby":
        return url.rstrip("/") + "/application"
    return url.rstrip("/") + "/apply"


def block_submission(route) -> None:
    """Safety net while filling: a stray click on a form button can never send the application."""
    request = route.request
    if request.method != "GET" and SUBMISSION.search(f"{request.url} {(request.post_data or '')[:200]}"):
        route.abort()
    else:
        route.continue_()


def block_all_sends(route) -> None:
    """For test runs: nothing typed or attached leaves the computer."""
    request = route.request
    body = (request.post_data or "").replace(": ", ":")
    if request.method == "GET" or ("non-user-graphql" in request.url and '"query":"query ' in body):
        route.continue_()
    else:
        route.abort()


def field_locator(page, key: str):
    return page.locator(f'[id="{key}"], [name="{key}"]').first


def choose_from_list(page, control, value: str) -> None:
    control.click(timeout=STEP_TIMEOUT_MS)
    typed = value.split(",")[0]
    control.fill(typed, timeout=STEP_TIMEOUT_MS)
    # Forms can keep other hidden option lists on the page, such as a phone country picker.
    visible = page.locator('[role="option"]:visible')
    visible.first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    exact = visible.filter(has_text=re.compile(rf"^\s*{re.escape(value)}\s*$", re.I))
    option = exact.first if exact.count() else visible.filter(has_text=typed).first
    option.click(timeout=STEP_TIMEOUT_MS)


def choose_school(page, control, school: str) -> None:
    """Ashby lists each school as its name, country, and domain on separate lines. Only an exact name is chosen,
    so a similar school such as another University of California campus is never picked."""
    control.click(timeout=STEP_TIMEOUT_MS)
    control.fill(school, timeout=STEP_TIMEOUT_MS)
    visible = page.locator('[role="option"]:visible')
    visible.first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
    for option in visible.all():
        if option.inner_text().split("\n")[0].strip().lower() == school.lower():
            option.click(timeout=STEP_TIMEOUT_MS)
            return
    raise PlaywrightError(f"School not listed: {school}")


def set_date(container, which: str, value: str) -> None:
    """Sets a month and year dropdown pair from a value such as 2015-09."""
    if not value:
        return
    year, _, month = value.partition("-")
    selects = container.locator(f'[id="_systemfield_education_history-{which}"] select')
    if month:
        selects.nth(0).select_option(value=str(int(month)), timeout=STEP_TIMEOUT_MS)
    selects.nth(1).select_option(value=year, timeout=STEP_TIMEOUT_MS)


def fill_education(page, container, value: str) -> None:
    school, degree, field_of_study, start, end = (value.split(" | ") + [""] * 5)[:5]
    choose_school(page, container.locator('input[role="combobox"]').first, school)
    for part, text in (("degree", degree), ("major", field_of_study)):
        if text:
            container.locator(f'[id="_systemfield_education_history-{part}"]').fill(text, timeout=STEP_TIMEOUT_MS)
    set_date(container, "startDate", start)
    set_date(container, "endDate", end)


def set_value(page, item: dict, value: str, files: dict[str, Path]) -> None:
    key, kind = item["key"], item["kind"]
    container = page.locator(f'[data-field-path="{key}"]')
    in_container = container.count() > 0
    if kind == "education" and in_container:
        fill_education(page, container, value)
    elif kind == "file":
        page.locator(f'input[type="file"][id="{key}"], input[type="file"][name="{key}"]').first.set_input_files(
            files[value], timeout=STEP_TIMEOUT_MS)
    elif kind == "yesno" and in_container:
        container.locator(f'button[data-option="{value.lower()}"]').click(timeout=STEP_TIMEOUT_MS)
    elif kind in ("select", "multi") and in_container:
        container.get_by_label(value, exact=True).check(timeout=STEP_TIMEOUT_MS)
    elif kind == "location" and in_container:
        choose_from_list(page, container.locator("input").first, value)
    else:
        control = field_locator(page, key)
        tag = control.evaluate("e => e.tagName.toLowerCase()", timeout=STEP_TIMEOUT_MS)
        if tag == "select":
            control.select_option(label=value, timeout=STEP_TIMEOUT_MS)
        elif control.get_attribute("role", timeout=STEP_TIMEOUT_MS) == "combobox":
            choose_from_list(page, control, value)
        else:
            control.fill(value, timeout=STEP_TIMEOUT_MS)


def fill_page(page, plan: list[dict], files: dict[str, Path]) -> list[dict]:
    """Fills what it can and returns the fields that could not be filled."""
    failed = []
    country = page.locator('[id="country"][role="combobox"]')
    if country.count():
        try:
            choose_from_list(page, country.first, "United States")
        except (PlaywrightTimeout, PlaywrightError):
            failed.append({"label": "Country", "reason": "Could not select it"})
    for item in plan:
        if item["action"] not in ("fill", "draft") or not item["value"]:
            continue
        if item["action"] == "draft" and has_placeholder(item["value"]):
            failed.append({"label": item["label"], "reason": PLACEHOLDER_REASON})
            continue
        try:
            set_value(page, item, item["value"], files)
        except (PlaywrightTimeout, PlaywrightError, KeyError):
            failed.append({"label": item["label"], "reason": "Could not fill this field"})
    return failed


def open_and_fill(job_id: str, url: str, plan: list[dict], files: dict[str, Path]) -> list[dict]:
    """Fills the form, then waits until the user closes the browser. The user clicks Submit."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        context = browser.new_context(no_viewport=True)
        context.route("**/*", block_submission)
        page = context.new_page()
        page.goto(apply_url(job_id, url), wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
        failed = fill_page(page, plan, files)
        context.unroute("**/*", block_submission)
        print("Filled. Review everything in the browser, complete any CAPTCHA, and click Submit yourself.")
        for item in failed:
            print(f"  Fill this in yourself: {item['label']}")
        print("Close the browser window when you are done.")
        try:
            page.wait_for_event("close", timeout=0)
        except PlaywrightError:
            pass
        try:
            browser.close()
        except PlaywrightError:
            pass
    return failed
