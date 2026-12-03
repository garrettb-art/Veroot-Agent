import base64
import hashlib
import hmac
import io
import json
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest
from PIL import Image

from app import rules
from app.config import Settings
from app.front import Event, attachments_in, comment_text, find_ids, verify_signature
from app.rules import ExistingEmployee, Extraction
from app.store import Store
from app.workflow import Agent

TODAY = date(2026, 12, 3)


# ----------------------------------------------------------------- rules
@pytest.mark.parametrize("done,exp", [
    (date(2025, 11, 21), date(2026, 12, 31)),
    (date(2026, 8, 24), date(2027, 9, 30)),
    (date(2026, 12, 1), date(2028, 1, 31)),
    (date(2025, 12, 15), date(2027, 1, 31)),
])
def test_change10_expiration_matches_veroot(done, exp):
    assert rules.change10_expiration(done) == exp


def good_extraction(**kw):
    x = Extraction(first_name="SAADIEQ", last_name="FAISON", twic_number="31071907",
                   twic_expiration="07/23/2030", driver_email="sfaison@gmail.com",
                   driver_phone="717-676-0595", twic_front_attachment="fil_1",
                   twic_back_attachment="fil_2", email_belongs_to_driver=True,
                   sender_emails=["dispatch@carrier.com"])
    return replace(x, **kw)


def test_plan_ok_sends_training():
    p = rules.build_plan(good_extraction(), ["dispatch@carrier.com"], ["tridentlogisticsllc.com"], TODAY)
    assert p.action == "add_new" and p.problems == []
    assert p.training_path == "send_training"
    assert p.fields["note"] == "TSA DRIVER // (717) 676-0595"
    assert p.fields["first_name"] == "Saadieq" and p.fields["date_of_hire"] == "12/03/2026"


def test_plan_valid_certificate_records_existing():
    x = good_extraction(change10_attachment="fil_3", change10_completion_date="11/21/2025", change10_score="90")
    p = rules.build_plan(x, [], [], TODAY)
    assert p.training_path == "record_existing" and not p.problems


def test_plan_expired_certificate_sends_training():
    x = good_extraction(change10_attachment="fil_3", change10_completion_date="10/01/2025", change10_score="90")
    p = rules.build_plan(x, [], [], TODAY)
    assert p.training_path == "send_training" and any("expired" in w for w in p.warnings)


@pytest.mark.parametrize("kw,needle", [
    ({"twic_back_attachment": ""}, "Back photo"),
    ({"driver_email": "dispatch@carrier.com"}, "sender's address"),
    ({"driver_email": "bob@tridentlogisticsllc.com"}, "company address"),
    ({"email_belongs_to_driver": False}, "may not be the driver's"),
    ({"twic_expiration": "01/01/2026"}, "expired"),
    ({"twic_number": "3107190"}, "8 digits"),
    ({"uncertain_fields": ["twic_number"]}, "Unsure"),
])
def test_plan_problems(kw, needle):
    p = rules.build_plan(good_extraction(**kw), ["dispatch@carrier.com"], ["tridentlogisticsllc.com"], TODAY)
    assert p.action == "stop" and any(needle in m for m in p.problems), p.problems


def test_existing_complete_means_nothing():
    e = ExistingEmployee("1702459", "Faison, Saadieq", "31071907", has_twic_photos=True,
                         change10_completed="11/21/2025", change10_expiration="12/31/2026", has_email=False)
    verdict, notes = rules.assess_existing(e, TODAY)
    assert verdict == "nothing" and "No email" in notes[0]


def test_existing_expired_needs_attention():
    e = ExistingEmployee("1", "X", has_twic_photos=True, change10_expiration="11/30/2026")
    assert rules.assess_existing(e, TODAY)[0] == "stop"


# ----------------------------------------------------------------- Front
def sign(secret, body, ts):
    return base64.b64encode(hmac.new(secret.encode(), f"{ts}:".encode() + body, hashlib.sha256).digest()).decode()


def test_signature():
    body = b'{"type":"assign"}'
    ts = str(int(time.time() * 1000))
    h = {"X-Front-Request-Timestamp": ts, "X-Front-Signature": sign("s3cret", body, ts)}
    assert verify_signature("s3cret", body, h)
    assert not verify_signature("wrong", body, h)
    assert not verify_signature("s3cret", body + b" ", h)


def test_parsing_helpers():
    conv = {"timeline": [{"type": "message", "id": "msg_a1"}, {"type": "comment", "id": "com_9",
                                                             "body": "@Onboarding approve please"},
                         {"type": "message", "id": "msg_b2"}]}
    assert find_ids(conv, "msg_") == ["msg_a1", "msg_b2"]
    assert "approve" in comment_text(conv, "com_9")
    msg = {"attachments": [{"id": "fil_x1", "filename": "front.jpg", "content_type": "image/jpeg"}]}
    assert attachments_in(msg)[0].filename == "front.jpg"
    assert [a.id for a in attachments_in("Attachments: fil_q7 (back.png)")] == ["fil_q7"]


# ----------------------------------------------------------------- workflow with fakes
def jpeg(color):
    buf = io.BytesIO()
    Image.new("RGB", (300, 200), color).save(buf, "JPEG")
    return buf.getvalue()


class FakeFront:
    def __init__(self):
        self.comments, self.tags, self.unassigned = [], [], 0
        self.comment_bodies = {"com_ok": "@Agent approve", "com_hi": "@Agent hello"}
        self.files = {"fil_1": jpeg("red"), "fil_2": jpeg("blue")}

    def read_conversation(self, conv):
        return {"timeline": [{"id": "msg_1"}] + [{"id": k, "body": v} for k, v in self.comment_bodies.items()]}

    def read_message(self, mid):
        return {"id": mid, "text": "Saadieq Faison // (717) 676-0595 // sfaison@gmail.com",
                "attachments": [{"id": "fil_1", "filename": "front.jpg"}, {"id": "fil_2", "filename": "back.jpg"}]}

    def attachment_url(self, aid):
        return f"https://dl/{aid}", {}

    def download(self, url):
        return self.files[url.rsplit("/", 1)[1]]

    def comment(self, conv, body):
        self.comments.append(body)

    def tag(self, conv, add=(), remove=()):
        self.tags.extend(add)

    def unassign(self, conv):
        self.unassigned += 1


class FakeVeroot:
    def __init__(self, existing=None):
        self.existing = existing or []
        self.calls = []

    def find_matches(self, first, last, twic):
        self.calls.append(("find", last))
        return list(self.existing)

    def fill_status(self, e, last):
        if ("upload", "TWIC") in self.calls:
            e.has_twic_photos = True
        return e

    def add_employee(self, f):
        self.calls.append(("add", f["last_name"]))

    def employee_id_for(self, *a):
        return "999"

    def record_change10(self, *a):
        self.calls.append(("record", a))

    def upload_document(self, emp, doc_type, path, desc="", exp=""):
        self.calls.append(("upload", doc_type))

    def send_training(self, emp, last):
        self.calls.append(("training", emp))


def fake_claude(extraction: Extraction):
    block = SimpleNamespace(type="tool_use", input=extraction.to_dict())
    return SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: SimpleNamespace(content=[block])))


def make_agent(tmp_path, veroot, extraction=None, dry_run=True):
    s = replace(Settings(), data_dir=str(tmp_path), dry_run=dry_run, require_approval=True)
    front = FakeFront()

    @contextmanager
    def factory(_settings):
        yield veroot

    agent = Agent(s, front, fake_claude(extraction or good_extraction()), Store(str(tmp_path)),
                  veroot_factory=factory, today=lambda: TODAY)
    return agent, front


def ev(i, typ, comment=""):
    return Event(event_id=f"act_{i}", type=typ, conversation_id="cnv_1", comment_id=comment)


def test_new_driver_full_flow_live(tmp_path):
    v = FakeVeroot()
    agent, front = make_agent(tmp_path, v, dry_run=False)
    agent.handle(ev(1, "assign"))
    assert "Ready to add" in front.comments[-1] and "31071907" in front.comments[-1]
    assert not any(c[0] == "add" for c in v.calls)          # nothing saved before approval
    agent.handle(ev(2, "mention", "com_hi"))                # mention without the word
    assert "approve" in front.comments[-1]
    agent.handle(ev(3, "mention", "com_ok"))
    kinds = [c[0] for c in v.calls]
    assert kinds.count("add") == 1 and ("upload", "TWIC") in v.calls and "training" in kinds
    assert "Driver onboarded" in front.comments[-1] and "Onboarded" in front.tags
    assert (tmp_path / "files" / "cnv_1" / "TWIC front and back.pdf").read_bytes()[:5] == b"%PDF-"
    agent.handle(ev(3, "mention", "com_ok"))                # duplicate delivery ignored
    assert kinds.count("add") == 1


def test_dry_run_saves_nothing(tmp_path):
    v = FakeVeroot()
    agent, front = make_agent(tmp_path, v, dry_run=True)
    agent.handle(ev(1, "assign"))
    agent.handle(ev(2, "mention", "com_ok"))
    assert "DRY RUN" in front.comments[-1]
    assert not any(c[0] in ("upload", "training") for c in v.calls)


def test_existing_complete_driver_does_nothing(tmp_path):
    e = ExistingEmployee("1702459", "Faison, Saadieq", "31071907", has_twic_photos=True,
                         change10_completed="11/21/2025", change10_expiration="12/31/2026")
    v = FakeVeroot([e])
    agent, front = make_agent(tmp_path, v)
    agent.handle(ev(1, "assign"))
    assert "nothing to do" in front.comments[-1]
    assert not any(c[0] == "add" for c in v.calls) and front.unassigned == 1


def test_missing_info_blocks_before_veroot(tmp_path):
    v = FakeVeroot()
    agent, front = make_agent(tmp_path, v, extraction=good_extraction(twic_back_attachment=""))
    agent.handle(ev(1, "assign"))
    assert "can't onboard" in front.comments[-1] and "Back photo" in front.comments[-1]
    assert v.calls == [] and "Onboard Needs Review" in front.tags


def test_approval_still_works_after_unassign(tmp_path):
    v = FakeVeroot()
    agent, front = make_agent(tmp_path, v, dry_run=False)
    agent.handle(ev(1, "assign"))
    assert front.unassigned == 1                       # agent hands it back while waiting
    agent.handle(ev(2, "unassign"))                    # its own unassign (or Front's timeout)
    agent.handle(ev(3, "mention", "com_ok"))
    assert [c[0] for c in v.calls].count("add") == 1


# ----------------------------------------------------------------- webhook endpoint
def test_webhook_endpoint(monkeypatch):
    monkeypatch.setenv("FRONT_SIGNING_SECRET", "s3cret")
    import importlib

    import app.main as main
    importlib.reload(main)
    from fastapi.testclient import TestClient

    client = TestClient(main.app)
    body = json.dumps({"event_id": "act_1", "type": "assign", "teammate_id": "tea_1",
                       "conversation_id": "cnv_1"}).encode()
    ts = str(int(time.time() * 1000))
    ok = client.post("/webhook", content=body,
                     headers={"x-front-request-timestamp": ts, "x-front-signature": sign("s3cret", body, ts)})
    assert ok.status_code == 200 and main.jobs.qsize() == 1
    bad = client.post("/webhook", content=body,
                      headers={"x-front-request-timestamp": ts, "x-front-signature": "nope"})
    assert bad.status_code == 401
