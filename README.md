# Trident Veroot onboarding agent (Front AI agent)

An AI teammate in Front that onboards new TSA independent-contractor drivers into Veroot,
following "How To Add A New Employee And Send Training".

## How it works for your team

1. A driver's info arrives in Front (TWIC front + back photos, personal email, phone, and a Change 10 certificate if they have one).
2. A teammate **assigns the conversation to the agent** (or a Front rule does, e.g. when the tag `Onboard Driver` is added).
3. The agent reads the email and attachments, then checks the rules:
   * front and back of the ID present, TWIC not expired
   * the email is the driver's own (not the sender's, not a company domain)
   * Change 10 certificate still valid (Veroot rule: end of the month, 1 year + 1 month after completion)
4. It searches Veroot (active and disassociated employees) for the driver.
   * **Already there with TWIC photos and valid Change 10:** comments "nothing to do", tags `Onboarded`, unassigns itself.
   * **Already there but something is missing:** comments what's missing, tags `Onboard Needs Review`, unassigns.
   * **Info missing or unclear:** comments what's needed, tags `Onboard Needs Review`, unassigns. Reassign once the info is in.
5. For a new driver it posts an internal comment with everything it will enter and unassigns itself. A teammate checks it against the ID and
   **@mentions the agent with the word "approve"**.
6. It then adds the employee, records or assigns Change 10, uploads the TWIC front and back as one PDF, verifies the
   result, comments with a link to the Veroot record, tags `Onboarded` and unassigns.

Nothing is changed in Veroot before step 5. With `DRY_RUN=true`, nothing is saved at all.

## Setup

### 1. Rotate the Front client secret
The secret was shared in a screenshot. In **Settings → Company → Agents → (your agent)**, regenerate it and keep the new one only in the hosting secrets.

### 2. Deploy the service
It's a Docker container (it includes a headless browser for Veroot). Any host that runs a container with
**at least 1 GB RAM**, a public **HTTPS** URL and a small **persistent disk** at `/data` works, for example
Render (web service + disk), Fly.io (machine + volume), or a small VM with Docker.

Set the environment variables from `.env.example` as secrets on the host:

| Variable | Where it comes from |
|---|---|
| `FRONT_SIGNING_SECRET`, `FRONT_OAUTH_URL`, `FRONT_CLIENT_ID`, `FRONT_CLIENT_SECRET`, `FRONT_MCP_URL` | Front agent credentials screen |
| `ANTHROPIC_API_KEY` | console.anthropic.com → API keys |
| `VEROOT_EMAIL`, `VEROOT_PASSWORD` | the dedicated Veroot agent user |
| `DRY_RUN`, `REQUIRE_APPROVAL` | leave both `true` to start |

Check it's running: `https://<your-host>/health` returns `{"ok": true, ...}`.

### 3. Finish the Front agent
* **Webhook URL:** `https://<your-host>/webhook`, then click **Send test event** (it should connect).
* **Permissions:** read conversations/messages/attachments, add comments, tag, assign. It does **not** need permission to send replies.
* **Escalation:** 20 minutes of inactivity is a safe value (a Veroot run takes a few minutes).
* **Tags:** create `Onboarded` and `Onboard Needs Review` (names are configurable).
* **Rule (optional):** "When tag `Onboard Driver` is added → assign to the agent". Teammates can also just assign it.

### 4. Test, then go live
1. With `DRY_RUN=true`, assign a real new-driver conversation. Check the agent's comment against the ID, then @mention it with "approve".
   It fills in the Add Employee form without saving and reports what it would have done.
2. Also try a driver who already exists (it should say "nothing to do") and one with a missing back photo (it should ask for it).
3. Set `DRY_RUN=false` and restart. Keep `REQUIRE_APPROVAL=true` until you trust the readings. Setting it to `false` makes the agent go
   straight from reading to saving.

## Running locally
```
pip install -r requirements.txt && python -m playwright install chromium
cp .env.example .env   # fill in, then export the variables
DATA_DIR=./data uvicorn app.main:app --port 8080
python -m pytest -q
```

## Files
* `app/main.py`: webhook endpoint (verifies Front's signature, deduplicates, one job at a time)
* `app/front.py`: Front OAuth token + MCP tools
* `app/extract.py`: Claude reads the email, TWIC photos and certificate
* `app/rules.py`: the guide's rules (tested in `tests/`)
* `app/veroot.py`: Veroot screens, using Veroot's own form field names
* `app/workflow.py`: the steps above
* Screenshots of every Veroot step are kept in `/data/screenshots` for auditing (they contain driver data; restrict access).

## Things to confirm on the first live run
* Front's MCP tool output format: parsing is deliberately loose, but check the first comment looks right.
* The Veroot training "Send Email" dialog: the agent clicks the button labeled "Send Email" after selecting exactly one employee.
* If Veroot changes its pages, the agent stops and comments instead of guessing; screenshots show where.
