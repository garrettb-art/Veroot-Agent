"""Business rules from the 'How To Add A New Employee And Send Training' guide.

Pure functions with no network access, so they are easy to test.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime

DATE_FMT = "%m/%d/%Y"


@dataclass
class Extraction:
    """What Claude read from the Front conversation."""
    first_name: str = ""
    last_name: str = ""
    twic_number: str = ""
    twic_expiration: str = ""          # mm/dd/yyyy
    driver_email: str = ""
    driver_phone: str = ""
    twic_front_attachment: str = ""    # attachment id
    twic_back_attachment: str = ""
    change10_attachment: str = ""
    change10_completion_date: str = ""  # mm/dd/yyyy
    change10_score: str = ""            # percent, digits only
    email_belongs_to_driver: bool = False
    sender_emails: list[str] = field(default_factory=list)
    uncertain_fields: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Extraction":
        known = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def parse_date(s: str) -> date | None:
    try:
        return datetime.strptime((s or "").strip(), DATE_FMT).date()
    except ValueError:
        return None


def fmt_date(d: date) -> str:
    return d.strftime(DATE_FMT)


def change10_expiration(completed: date) -> date:
    """Veroot keeps Change 10 valid to the end of the month, one year and one month
    after completion (11/21/2025 -> 12/31/2026, 08/24/2026 -> 09/30/2027)."""
    month = completed.month + 1
    year = completed.year + 1
    if month > 12:
        month -= 12
        year += 1
    return date(year, month, calendar.monthrange(year, month)[1])


def change10_is_valid(completed: date | None, today: date) -> bool:
    return completed is not None and today <= change10_expiration(completed)


def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"
    return (phone or "").strip()


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def email_problem(email: str, sender_addresses: list[str], blocked_domains: list[str]) -> str | None:
    e = (email or "").strip().lower()
    if not e:
        return "No driver email was found."
    if not EMAIL_RE.match(e):
        return f"'{email}' is not a valid email address."
    if e in {s.lower() for s in sender_addresses}:
        return f"{email} is the sender's address, not the driver's own email."
    domain = e.split("@", 1)[1]
    if domain in blocked_domains:
        return f"{email} is a company address ({domain}); the driver's personal email is required."
    return None


@dataclass
class Plan:
    """What the agent intends to do in Veroot."""
    action: str                    # "add_new" | "nothing" | "stop"
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    training_path: str = ""        # "record_existing" | "send_training"
    fields: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def build_plan(x: Extraction, sender_addresses: list[str], blocked_domains: list[str], today: date) -> Plan:
    """Check the guide's rules. Does not look at Veroot (duplicates are checked separately)."""
    problems: list[str] = []
    warnings: list[str] = []

    if not x.twic_front_attachment:
        problems.append("Front photo of the TWIC/ID is missing.")
    if not x.twic_back_attachment:
        problems.append("Back photo of the TWIC/ID is missing.")
    if not x.first_name or not x.last_name:
        problems.append("Could not read the driver's full name from the ID.")
    if not re.fullmatch(r"\d{8}", x.twic_number or ""):
        problems.append(f"TWIC number '{x.twic_number}' does not look right (expected 8 digits).")

    twic_exp = parse_date(x.twic_expiration)
    if not twic_exp:
        problems.append("Could not read the TWIC expiration date.")
    elif twic_exp < today:
        problems.append(f"TWIC expired on {x.twic_expiration}.")
    elif (twic_exp - today).days <= 60:
        warnings.append(f"TWIC expires soon ({x.twic_expiration}).")

    ep = email_problem(x.driver_email, sender_addresses, blocked_domains)
    if ep:
        problems.append(ep)
    elif not x.email_belongs_to_driver:
        problems.append(f"{x.driver_email} may not be the driver's own email (it does not match the driver's name). Please confirm.")

    phone = normalize_phone(x.driver_phone)
    if not re.fullmatch(r"\(\d{3}\) \d{3}-\d{4}", phone):
        problems.append("Driver phone number is missing or unreadable.")

    for f_ in x.uncertain_fields:
        problems.append(f"Unsure about '{f_}' from the photos. Please check it.")

    training_path = "send_training"
    c10 = parse_date(x.change10_completion_date)
    if x.change10_attachment:
        if c10 and change10_is_valid(c10, today):
            training_path = "record_existing"
            if not re.fullmatch(r"\d{1,3}", x.change10_score or ""):
                problems.append("Change 10 certificate attached but the test score could not be read.")
        elif c10:
            warnings.append(
                f"Change 10 certificate from {x.change10_completion_date} expired "
                f"{fmt_date(change10_expiration(c10))}; training will be sent."
            )
        else:
            problems.append("Change 10 certificate attached but the completion date could not be read.")

    fields = {
        "first_name": x.first_name.strip().title(),
        "last_name": x.last_name.strip().title(),
        "email": x.driver_email.strip().lower(),
        "date_of_hire": fmt_date(today),
        "note": f"TSA DRIVER // {phone}",
        "twic_number": x.twic_number,
        "twic_expiration": x.twic_expiration,
        "change10_completion_date": x.change10_completion_date if training_path == "record_existing" else "",
        "change10_score": x.change10_score if training_path == "record_existing" else "",
    }
    return Plan(
        action="stop" if problems else "add_new",
        problems=problems,
        warnings=warnings,
        training_path=training_path,
        fields=fields,
    )


@dataclass
class ExistingEmployee:
    employee_id: str
    name: str
    twic_number: str = ""
    disassociated: bool = False
    has_twic_photos: bool = False
    change10_completed: str = ""
    change10_expiration: str = ""
    has_email: bool = True


def assess_existing(e: ExistingEmployee, today: date) -> tuple[str, list[str]]:
    """For a driver already in Veroot: 'nothing' if complete, else 'stop' with what is missing."""
    missing: list[str] = []
    if e.disassociated:
        missing.append("The employee is in the Disassociated list.")
    if not e.has_twic_photos:
        missing.append("TWIC front and back photos are not on file.")
    exp = parse_date(e.change10_expiration)
    if exp is None:
        c = parse_date(e.change10_completed)
        exp = change10_expiration(c) if c else None
    if exp is None:
        missing.append("No Change 10 Direct Emp. training on record.")
    elif today > exp:
        missing.append(f"Change 10 Direct Emp. expired {fmt_date(exp)}.")
    if not e.has_email:
        missing.append("No email address on the Veroot record (needed before training can be sent).")
    if missing and missing == ["No email address on the Veroot record (needed before training can be sent)."]:
        # Complete per the guide; the missing email is only a note for later.
        return "nothing", missing
    return ("stop" if missing else "nothing"), missing
