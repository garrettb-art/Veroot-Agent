"""Veroot automation with Playwright.

Selectors come from Veroot's own form field names, recorded on 12/03/2026:
  login:          userEmail, userPassword, [name=login]
  add employee:   /dashboard/addemployee, form#employeeForm
  edit employee:  /dashboard/editemployee/{id}  (training_form[10001] = Change 10 Direct Emp.)
  add document:   /dashboard/employee/{id}  #emp-doc-add-type, #documentExpirationDate,
                  #documentDescription, #documentUpload, [name=Fsaving1]
  training:       /employee_training/training_assignment?search=...
                  input.training_assignment_checkbox[data-employeeid][data-account_training_id]
"""
from __future__ import annotations

import logging
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime
from urllib.parse import quote

from .rules import ExistingEmployee

log = logging.getLogger(__name__)

NAME_FILTER = 'input[placeholder^="Type first OR last name"]'


class VerootError(RuntimeError):
    pass


class Veroot:
    def __init__(self, page, base: str, email: str, password: str, facility_id: str,
                 change10_id: str, dry_run: bool, shots_dir: str):
        self.page = page
        self.base = base.rstrip("/")
        self.email = email
        self.password = password
        self.facility_id = facility_id
        self.c10 = change10_id
        self.dry_run = dry_run
        self.shots_dir = shots_dir
        os.makedirs(shots_dir, exist_ok=True)

    # --- helpers --------------------------------------------------------
    def goto(self, path: str) -> None:
        self.page.goto(self.base + path, wait_until="domcontentloaded")
        if "/login" in self.page.url:
            self.login()
            self.page.goto(self.base + path, wait_until="domcontentloaded")

    def shot(self, label: str) -> str:
        path = os.path.join(self.shots_dir, f"{datetime.now():%Y%m%d-%H%M%S}-{label}.png")
        try:
            self.page.screenshot(path=path, full_page=True)
        except Exception:  # screenshots are best effort
            log.exception("screenshot failed")
        return path

    def set_value(self, selector: str, value: str) -> None:
        """Fill text and date fields; date pickers may be read-only, so fall back to JS."""
        loc = self.page.locator(selector).first
        try:
            loc.fill(value, timeout=5000)
        except Exception:
            loc.evaluate("(el, v) => { el.value = v; el.dispatchEvent(new Event('change', {bubbles:true})); }", value)

    def submit(self, selector: str, label: str) -> None:
        if self.dry_run:
            log.info("DRY RUN: would click %s (%s)", selector, label)
            self.shot(f"dryrun-{label}")
            return
        with self.page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
            self.page.locator(selector).first.click()
        self.shot(label)

    # --- session --------------------------------------------------------
    def login(self) -> None:
        self.page.goto(self.base + "/login", wait_until="domcontentloaded")
        if "/login" not in self.page.url:
            return
        self.page.fill('input[name="userEmail"]', self.email)
        self.page.fill('input[name="userPassword"]', self.password)
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            self.page.click('input[name="login"]')
        if "/login" in self.page.url:
            raise VerootError("Veroot login failed (check VEROOT_EMAIL / VEROOT_PASSWORD).")

    # --- reading --------------------------------------------------------
    def search(self, name: str, disassociated: bool = False) -> list[ExistingEmployee]:
        self.goto("/employees/disassociated" if disassociated else "/employees")
        box = self.page.locator(NAME_FILTER).first
        box.fill(name)
        with self.page.expect_navigation(wait_until="domcontentloaded"):
            box.press("Enter")
        results: list[ExistingEmployee] = []
        for link in self.page.locator('a[href*="/dashboard/employee/"]').all():
            href = link.get_attribute("href") or ""
            m = re.search(r"/dashboard/employee/(\d+)", href)
            if not m:
                continue
            row_text = link.evaluate("el => (el.closest('tr') || el.parentElement).innerText")
            twic = re.search(r"TWIC:\s*(\d+)", row_text or "")
            results.append(ExistingEmployee(
                employee_id=m.group(1),
                name=link.inner_text().strip(),
                twic_number=twic.group(1) if twic else "",
                disassociated=disassociated,
            ))
        # de-duplicate by id
        return list({e.employee_id: e for e in results}.values())

    def find_matches(self, first: str, last: str, twic: str) -> list[ExistingEmployee]:
        found: dict[str, ExistingEmployee] = {}
        for dis in (False, True):
            for term in (last, first):
                for e in self.search(term, disassociated=dis):
                    n = e.name.lower()
                    name_match = last.lower() in n and first.lower() in n
                    if name_match or (twic and e.twic_number == twic):
                        found[e.employee_id] = e
        return list(found.values())

    def fill_status(self, e: ExistingEmployee, last_name: str) -> ExistingEmployee:
        # Documents on the employee page
        self.goto(f"/dashboard/employee/{e.employee_id}")
        docs = self.page.locator("body").inner_text()
        doc_section = docs[docs.find("Documents for"):] if "Documents for" in docs else docs
        lines = [l for l in doc_section.splitlines() if l.strip()]
        twic_docs = [l for l in lines if l.startswith("TWIC\t") or l.startswith("ID\t")]
        photo_docs = [l for l in lines if l.startswith("Employee Photo") and "twic" in l.lower()]
        e.has_twic_photos = bool(twic_docs) or len(photo_docs) >= 2
        # Training on the dashboard
        self.goto(f"/employee_training/training_assignment?search={quote(last_name)}&limit=100")
        cb = self.page.locator(
            f'input.training_assignment_checkbox[data-employeeid="{e.employee_id}"]'
            f'[data-account_training_id="{self.c10}"]').first
        if cb.count():
            e.has_email = bool(cb.get_attribute("data-employeeemailaddress"))
            row = cb.evaluate("el => el.closest('tr').innerText")
            dates = re.findall(r"\d{2}/\d{2}/\d{4}", row or "")
            if len(dates) >= 2:
                e.change10_completed, e.change10_expiration = dates[0], dates[-1]
            elif len(dates) == 1:
                e.change10_completed = dates[0]
        return e

    def employee_id_for(self, first: str, last: str, twic: str) -> str:
        for e in self.search(last):
            if e.twic_number == twic or (first.lower() in e.name.lower() and last.lower() in e.name.lower()):
                return e.employee_id
        raise VerootError("Could not find the employee after saving.")

    # --- writing --------------------------------------------------------
    def add_employee(self, f: dict) -> None:
        self.goto("/dashboard/addemployee")
        p = self.page
        p.select_option('select[name="employeeFacilityId"]', self.facility_id)
        self.set_value('input[name="employeeFirstName"]', f["first_name"])
        self.set_value('input[name="employeeLastName"]', f["last_name"])
        self.set_value('input[name="employeeEmailAddress"]', f["email"])
        p.check('input[name="employeeIndependentContractor"]')
        self.set_value('input[name="employeeDateOfHire"]', f["date_of_hire"])
        p.fill('textarea[name="employeeNote"]', f["note"])
        self.set_value('input[name="employeeTWICNumber"]', f["twic_number"])
        self.set_value('input[name="employeeTWICNumberExpDate"]', f["twic_expiration"])
        self.submit('#employeeForm input[type="submit"]', "add-employee")

    def record_change10(self, employee_id: str, completed: str, score: str) -> None:
        self.goto(f"/dashboard/editemployee/{employee_id}")
        self.set_value(f'input[name="training_form[{self.c10}][date]"]', completed)
        self.set_value(f'input[name="training_form[{self.c10}][score]"]', score)
        self.submit('#employeeForm input[type="submit"]', "record-change10")

    def upload_document(self, employee_id: str, doc_type: str, file_path: str,
                        description: str = "", expiration: str = "") -> None:
        self.goto(f"/dashboard/employee/{employee_id}")
        self.page.select_option("#emp-doc-add-type", doc_type)
        if expiration:
            self.set_value("#documentExpirationDate", expiration)
        if description:
            self.page.fill("#documentDescription", description)
        self.page.set_input_files("#documentUpload", file_path)
        self.submit('input[name="Fsaving1"]', f"upload-{doc_type.replace(' ', '-').lower()}")

    def send_training(self, employee_id: str, last_name: str) -> None:
        self.goto(f"/employee_training/training_assignment?search={quote(last_name)}&limit=100")
        cb = self.page.locator(
            f'input.training_assignment_checkbox[data-employeeid="{employee_id}"]'
            f'[data-account_training_id="{self.c10}"]').first
        if not cb.count():
            raise VerootError("Change 10 Direct Emp. row not found on the Training Dashboard.")
        if cb.is_disabled():
            raise VerootError("Training checkbox is disabled (the employee likely has no email in Veroot).")
        cb.check()
        btn = self.page.locator("#assignTrainingRemindersTop")
        label = btn.inner_text()
        if "(1)" not in label:
            raise VerootError(f"Expected exactly 1 employee selected, button says: {label!r}")
        btn.click()
        send = self.page.get_by_role("button", name=re.compile(r"send email", re.I)).or_(
            self.page.locator('input[type="submit"][value*="Send Email" i]')).first
        send.wait_for(state="visible", timeout=15000)
        self.shot("training-email-dialog")
        if self.dry_run:
            log.info("DRY RUN: would click Send Email")
            return
        send.click()
        time.sleep(3)
        self.shot("training-sent")


@contextmanager
def open_veroot(settings, headless: bool = True):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        ctx = browser.new_context(viewport={"width": 1400, "height": 1000})
        page = ctx.new_page()
        page.set_default_timeout(30000)
        v = Veroot(page, settings.veroot_base, settings.veroot_email, settings.veroot_password,
                   settings.veroot_facility_id, settings.veroot_change10_training_id,
                   settings.dry_run, os.path.join(settings.data_dir, "screenshots"))
        try:
            v.login()
            yield v
        finally:
            ctx.close()
            browser.close()
