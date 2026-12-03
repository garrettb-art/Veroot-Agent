"""What the agent does for each Front event."""
from __future__ import annotations

import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import extract as ex
from .front import Event, as_text, attachments_in, comment_text, find_ids
from .pdf import images_to_pdf
from .rules import ExistingEmployee, Extraction, Plan, assess_existing, build_plan
from .veroot import open_veroot

log = logging.getLogger(__name__)

MAX_ATTACHMENTS = 12
MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024
APPROVE_HELP = "To go ahead, mention me in a comment with the word \"{word}\"."


def today_eastern() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


class Agent:
    def __init__(self, settings, front, claude, store, veroot_factory=open_veroot, today=today_eastern):
        self.s = settings
        self.front = front
        self.claude = claude
        self.store = store
        self.veroot_factory = veroot_factory
        self.today = today

    # ------------------------------------------------------------------ routing
    def handle(self, event: Event) -> None:
        if not event.conversation_id.startswith("cnv_"):
            log.info("ignoring event without a real conversation (test event?): %s", event)
            return
        if not self.store.first_time_seen(event.event_id):
            log.info("duplicate event %s", event.event_id)
            return
        state = self.store.get(event.conversation_id)
        status = state[0] if state else None
        log.info("event %s on %s (status=%s)", event.type, event.conversation_id, status)

        # The agent unassigns itself after posting its plan (Front would otherwise auto-unassign it
        # after the escalation timeout), so an unassign never cancels a pending approval.
        if event.type == "unassign":
            return
        if status == "running":
            return
        if event.type == "assign":  # a new assignment always starts fresh
            self.prepare(event.conversation_id)
            return
        if event.type == "inbound":
            if status not in ("awaiting_approval", "done"):
                self.prepare(event.conversation_id)
            return
        if event.type == "mention":
            text = comment_text(self.front.read_conversation(event.conversation_id), event.comment_id).lower()
            if self.s.approve_word in text and status == "awaiting_approval":
                self.execute(event.conversation_id)
            elif status == "awaiting_approval":
                self.front.comment(event.conversation_id, APPROVE_HELP.format(word=self.s.approve_word))
            else:
                self.prepare(event.conversation_id)

    # ------------------------------------------------------------------ step 1: read + check
    def prepare(self, conv: str) -> None:
        try:
            self._prepare(conv)
        except Exception as e:  # never leave a conversation silently stuck
            log.exception("prepare failed")
            self._fail(conv, f"I hit an error while reading this conversation: {e}")

    def _prepare(self, conv: str) -> None:
        today = self.today()
        conversation = self.front.read_conversation(conv)
        messages = [self.front.read_message(mid) for mid in find_ids(conversation, "msg_")[:15]]

        loaded: list[ex.LoadedAttachment] = []
        skipped: list[str] = []
        for m in messages:
            for ref in attachments_in(m):
                if len(loaded) >= MAX_ATTACHMENTS:
                    break
                url, _ = self.front.attachment_url(ref.id)
                data = self.front.download(url)
                if len(data) > MAX_ATTACHMENT_BYTES or not ex.kind(data):
                    skipped.append(ref.filename or ref.id)
                    continue
                loaded.append(ex.LoadedAttachment(ref, data))

        thread_text = as_text(conversation) + "\n\n" + "\n\n".join(as_text(m) for m in messages)
        x = ex.extract(self.claude, self.s.claude_model, thread_text, loaded, today)
        plan = build_plan(x, x.sender_emails, self.s.blocked_email_domains, today)
        if skipped:
            plan.warnings.append("Skipped attachments I can't read (convert HEIC/other formats to JPG or PDF): "
                                 + ", ".join(skipped))

        if plan.problems:
            self._block(conv, "I can't onboard this driver yet:\n" + _bullets(plan.problems)
                        + _warnings(plan) + "\n\nOnce the missing details are in this conversation, assign it to me again.",
                        {"extraction": x.to_dict(), "plan": plan.to_dict()})
            return

        f = plan.fields
        with self.veroot_factory(self.s) as v:
            matches = v.find_matches(f["first_name"], f["last_name"], f["twic_number"])
            matches = [v.fill_status(e, e.name.split(",")[0].strip() or f["last_name"]) for e in matches]

        if matches:
            self._report_existing(conv, matches, today, x, plan)
            return

        files = self._save_files(conv, x, loaded)
        data = {"extraction": x.to_dict(), "plan": plan.to_dict(), "files": files}
        self.store.put(conv, "awaiting_approval", data)
        summary = _summary(plan)
        if self.s.require_approval:
            self.front.comment(conv, "Ready to add this driver to Veroot. Please check these details against the ID:\n"
                               + summary + _warnings(plan) + "\n\n" + APPROVE_HELP.format(word=self.s.approve_word))
            self.front.unassign(conv)
        else:
            self.front.comment(conv, "Adding this driver to Veroot:\n" + summary + _warnings(plan))
            self.execute(conv)

    def _report_existing(self, conv, matches, today, x: Extraction, plan: Plan) -> None:
        lines, all_complete = [], True
        for e in matches:
            verdict, notes = assess_existing(e, today)
            link = f"{self.s.veroot_base}/dashboard/employee/{e.employee_id}"
            exp = e.change10_expiration or "none"
            head = f"{e.name} (TWIC {e.twic_number or '?'}, Change 10 valid to {exp}): {link}"
            if verdict == "nothing":
                lines.append(f"- Already onboarded, nothing to do. {head}" + (f"\n  Note: {notes[0]}" if notes else ""))
            else:
                all_complete = False
                lines.append(f"- Existing record needs attention. {head}\n" + "\n".join(f"  * {n}" for n in notes))
        body = "This driver is already in Veroot, so I did not add a new employee.\n" + "\n".join(lines)
        data = {"extraction": x.to_dict(), "plan": plan.to_dict()}
        if all_complete:
            self.front.comment(conv, body)
            self.front.tag(conv, add=[self.s.tag_done])
            self.store.put(conv, "done", data)
            self.front.unassign(conv)
        else:
            self._block(conv, body + "\n\nA teammate needs to update the existing record.", data)

    # ------------------------------------------------------------------ step 2: write to Veroot
    def execute(self, conv: str) -> None:
        state = self.store.get(conv)
        if not state or state[0] != "awaiting_approval":
            return
        data = state[1]
        self.store.put(conv, "running", data)
        try:
            self._execute(conv, data)
        except Exception as e:
            log.exception("execute failed")
            self._fail(conv, f"Something went wrong while updating Veroot, so I stopped: {e}\n"
                             "Please check the employee in Veroot before retrying; part of the work may be saved.",
                       data)

    def _execute(self, conv: str, data: dict) -> None:
        plan = data["plan"]
        f = plan["fields"]
        files = data["files"]
        done: list[str] = []
        with self.veroot_factory(self.s) as v:
            if v.find_matches(f["first_name"], f["last_name"], f["twic_number"]):
                raise RuntimeError("A matching employee appeared in Veroot since I checked. Nothing was changed.")
            v.add_employee(f)
            done.append("Added employee")
            if self.s.dry_run:
                self.store.put(conv, "done", data)
                self.front.comment(conv, "DRY RUN: I filled in the Add Employee form but did not save it. "
                                   "Nothing was changed in Veroot. Training would be: "
                                   + _training_text(plan) + "\nSet DRY_RUN=false to go live.")
                self.front.unassign(conv)
                return
            emp_id = v.employee_id_for(f["first_name"], f["last_name"], f["twic_number"])
            if plan["training_path"] == "record_existing":
                v.record_change10(emp_id, f["change10_completion_date"], f["change10_score"])
                done.append(f"Recorded Change 10 completed {f['change10_completion_date']} ({f['change10_score']}%)")
                if files.get("change10"):
                    v.upload_document(emp_id, "Change 10 Certificate", files["change10"], "CHANGE 10 CERT")
                    done.append("Uploaded Change 10 certificate")
            v.upload_document(emp_id, "TWIC", files["twic"], "TWIC FRONT AND BACK", f["twic_expiration"])
            done.append("Uploaded TWIC (front and back)")
            if plan["training_path"] == "send_training":
                v.send_training(emp_id, f["last_name"])
                done.append("Assigned Change 10 Direct Emp. and sent the training email")
            check = v.fill_status(ExistingEmployee(emp_id, f["last_name"]), f["last_name"])

        link = f"{self.s.veroot_base}/dashboard/employee/{emp_id}"
        notes = []
        if not check.has_twic_photos:
            notes.append("TWIC upload not visible on the employee page; please check.")
        self.front.comment(conv, "Driver onboarded in Veroot:\n" + _bullets(done) + f"\n{link}"
                           + ("\n\nPlease check:\n" + _bullets(notes) if notes else ""))
        self.front.tag(conv, add=[self.s.tag_needs_human] if notes else [self.s.tag_done])
        self.store.put(conv, "done", {**data, "employee_id": emp_id})
        self.front.unassign(conv)

    # ------------------------------------------------------------------ helpers
    def _save_files(self, conv: str, x: Extraction, loaded: list[ex.LoadedAttachment]) -> dict:
        folder = os.path.join(self.s.data_dir, "files", conv)
        os.makedirs(folder, exist_ok=True)
        by_id = {a.meta.id: a.data for a in loaded}
        files = {}
        front, back = by_id.get(x.twic_front_attachment), by_id.get(x.twic_back_attachment)
        imgs = [d for d in (front, back) if d and ex.kind(d) == "image"]
        twic_path = os.path.join(folder, "TWIC front and back.pdf")
        if len(imgs) == 2:
            images_to_pdf(imgs, twic_path)
        else:  # e.g. both sides already in one PDF
            with open(twic_path, "wb") as fh:
                fh.write(front or back)
        files["twic"] = twic_path
        c10 = by_id.get(x.change10_attachment)
        if c10:
            path = os.path.join(folder, "Change 10 certificate." + ("pdf" if ex.kind(c10) == "pdf" else "jpg"))
            with open(path, "wb") as fh:
                fh.write(c10)
            files["change10"] = path
        return files

    def _block(self, conv: str, body: str, data: dict) -> None:
        self.front.comment(conv, body)
        self.front.tag(conv, add=[self.s.tag_needs_human])
        self.store.put(conv, "blocked", data)
        self.front.unassign(conv)

    def _fail(self, conv: str, body: str, data: dict | None = None) -> None:
        try:
            self.front.comment(conv, body)
            self.front.tag(conv, add=[self.s.tag_needs_human])
            self.front.unassign(conv)
        except Exception:
            log.exception("could not report failure to Front")
        self.store.put(conv, "error", data or {})


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items)


def _warnings(plan: Plan | dict) -> str:
    w = plan.warnings if isinstance(plan, Plan) else plan.get("warnings", [])
    return ("\n\nHeads up:\n" + _bullets(w)) if w else ""


def _training_text(plan: Plan | dict) -> str:
    p = plan if isinstance(plan, dict) else plan.to_dict()
    f = p["fields"]
    if p["training_path"] == "record_existing":
        return (f"record existing Change 10 (completed {f['change10_completion_date']}, "
                f"score {f['change10_score']}%) and upload the certificate; no training email")
    return "assign Change 10 Direct Emp. and send the training email"


def _summary(plan: Plan) -> str:
    f = plan.fields
    return _bullets([
        f"Name: {f['first_name']} {f['last_name']}",
        f"Email: {f['email']}",
        f"Note: {f['note']}",
        f"TWIC: {f['twic_number']}, expires {f['twic_expiration']}",
        f"Hire date: {f['date_of_hire']}",
        f"Training: {_training_text(plan)}",
        "Documents: TWIC front and back (one PDF)",
    ])
