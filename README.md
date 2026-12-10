# CITSignups
 Purpose: To securely facilitate signing up for CIT events
#How to use
 - [General user manual](https://docs.google.com/document/d/1NkhQBlwExm0ig8_0kzieTy0qd2A5U5ilzeU700gAGMs/edit?tab=t.0#heading=h.ibdwoqy4tz5v)
 - [Admin user manual](https://docs.google.com/document/d/1EDiKRnn3x5_KuNLqAaoTwsqLbQ8ZOH2zH-c5zkG8RF4/edit?tab=t.0#heading=h.4qh0efgg0thm)
 - [Maintenance user manual](https://docs.google.com/document/d/1tfYS74Nv0NLoWpE0FAGV9mauBR90ubmLTtGlvcxQeu4/edit?tab=t.0#heading=h.vjhh2i1qbb99)
#
 Environment setup:
 - Set `DATABASE_URI` with your PostgreSQL host and port (example: `postgresql://user:pass@host:5433/dbname`)
 - Set `DB_PORT=5433` so direct `psycopg2` connections use the correct database port
 - Set `APP_PORT=5433` if you want Flask to run on port 5433 locally

 Progress:
 - Colors, font, and general theme of website established
 - Register and sign in functionality
 - Functionality for admin with admin code
 - Functionality to sign up to bring an item for an event and delete that item
 - Admin can create an event and then create tables for that event
#
 Future updates:
 - Calendar (in progress)
 - RSVP functionality

## Forgot password

The login page links to **Forgot password?**. DRSU uses its own bcrypt passwords,
not school Google/SSO passwords. Registration creates a `User` only after email
confirmation; reset mail goes only to that stored address, never a pending signup
or an alternate address submitted with the reset form.

Reset links expire after 30 minutes. An atomic password update makes them
single-use, including simultaneous submissions, and invalidates earlier links.
New passwords follow the existing eight-character minimum and bcrypt's 72-byte
limit. Success returns to normal login. Existing sessions on other devices remain
valid under DRSU's current session system; this change does not redesign it.

The request page gives the same result for existing and unknown accounts. Account
lookup and mail run in bounded background workers so SMTP latency does not expose
account existence. There is a one-minute per-address cooldown within each server
process and a ten-second SMTP socket timeout. The small queue is not durable:
requests may be lost during a restart or rejected when busy; users can retry after
a minute. Logs report failures without addresses or reset links.

No database migration is needed. Install the updated `requirements.txt`, which
includes `email-validator` for the form's existing WTForms email validator. Reset
mail reuses the current SMTP settings. Links use the trusted
`PASSWORD_RESET_BASE_URL` environment setting (default `https://drhscit.org`),
never the request's Host header. Set it to the canonical HTTPS origin if the site
moves. It must not contain the `/drsu` path, which the reset flow adds.

For local startup, use `python -m flask --app wsgi run --host 127.0.0.1 --port 5433`
and open `http://127.0.0.1:5433/drsu/`. Run this only with your isolated test database
and mock mail configuration when testing. `wsgi.py` calls `create_app()` to register
the routes; `--app app` instead selects the uninitialized module-level application
and can return 404. The login view is `index()` in `app.py` and its template is
`templates/login.html`; `templates/index.html` is the separate events page.

The login validation correction and `{{ form.hidden_tag() }}` in the login form
must be copied together. Adding only the missing `()` to `validate_on_submit()`
would make login fail because the old form has no CSRF token.

Run `python -m unittest discover -s tests` for the isolated reset and reminder
tests, and `python tests/verify_event_flows.py .` for existing event checks. Reset
tests exercise the real login/registration/reset routes with synthetic accounts,
temporary SQLite and mocked email, including expiry, replay, concurrent use,
CSRF, invalid passwords, unknown accounts and mail/database failures. Production
PostgreSQL, mail-provider credentials and actual inbox delivery still require a
separate launch check.

## Automatic event reminders

Admins can open **Send Reminder**, edit the email, choose **Days before the event**
and **Send at (Eastern time)**, then select **Save automatic reminder**. There is
one automatic reminder per event; saving again replaces it. The page shows its
status and offers cancellation. Manual **Send Reminders** still sends immediately.
Both methods use the edited subject and message.

Schedules are stored in the database and follow changes to the event date. At send
time, the worker gets the current participant list and sends once per email address.
Archived, deleted, or past events are skipped. Eastern daylight-saving time is
handled automatically; during the repeated fall hour the first occurrence is used.

### Server setup

These fork changes do not enable a live server job. After deploying:

1. Install `requirements.txt` in the application's virtual environment. Starting
   the app creates `event_reminder_schedules` through its existing `db.create_all()`.
2. Configure the existing mail and database environment variables. The cron process
   must use the same `.env` file/environment and app directory as the web service.
3. As the service account, add this cron entry (adjust the virtual environment path
   if necessary; the deployment workflow uses `/home/drsu/www`):

   ```cron
   * * * * * cd /home/drsu/www && /home/drsu/www/venv/bin/flask --app wsgi send-due-reminders
   ```

   For the nested application copy, run from its directory instead. Install only
   one job for the deployed application. Jobs check every minute and claim each
   schedule before sending, preventing overlapping runs from sending it twice.

Failed sends are shown on the reminder page, with the number sent. They are not
automatically retried, avoiding duplicate emails after a partial failure. If the
worker stops mid-send, the status stays **Sending**; check mail/server logs before
manually recovering that schedule. A successful SMTP submission is not proof of
inbox delivery. Monitor cron/server logs so an inactive worker is detected.

Run the isolated checks from the repository root (Python requirements and Node.js
must be installed):

```sh
python -m unittest discover -s tests
python tests/verify_event_flows.py .
python tests/verify_event_flows.py "DRSU Sign-Ups Application"
cd "DRSU Sign-Ups Application"
python -m unittest discover -s ../tests
```

These checks use SQLite fixtures, synthetic accounts, and a loopback SMTP capture
server. They cover the actual event routes/templates, calendar click JavaScript,
uploads, unlimited signups, permission sorting, and manual/scheduled reminders.
They do not validate the production PostgreSQL schema or mail-provider credentials.
When event details change, review the saved email text: the send date follows the
event date, but a saved custom email is not rewritten automatically.

## Unlimited donations and holiday background

Set **Max Entries** to `999` for unlimited signups. The table shows the number signed
up and keeps its signup button available even after 999 entries. Other limits keep
their existing remaining-slots display.

The holiday image is `static/images/WinterGatheringHoliday.png` in both app copies.
To assign it to the existing Winter Gathering record after deploying, run
`scripts/set_winter_background.sql` once against the event database, or select the
image in **Edit Event**. This is a one-time choice; later image uploads remain editable.
The image was created with the built-in image generator using this prompt:

> Create a winter holiday background for a school event card: snowy evergreen branches, warm fairy lights, deep blue dusk, and open space for the event title. Wide landscape composition, welcoming and festive, polished illustration. No text, logos, or watermark.
