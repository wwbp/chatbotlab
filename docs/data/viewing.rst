Viewing Data
============

You can review all collected conversation and participant data from the
**ChatbotLab admin panel** or by connecting to the database directly.

Admin panel
-----------

Access the admin interface at:

``https://<your-domain>/api/admin``

Participant data needs the **Data viewer** role (or a superuser account).
Under **Participant data** you can browse:

- **Studies:** one row per study name, with conversation, condition and
  utterance counts, links to that study's conversations and utterances, and a
  one-file download (see :doc:`exporting`)
- **Conversations:** one row per session; opening one shows the full
  transcript
- **Utterances:** individual messages with timestamps and moderation results
- **Survey responses:** answers the survey tool sent before the chat
- **Keystrokes:** typing and time-on-page logs

Bots and personas are under **Study setup**.

Filtering
---------

Start from **Studies** to jump to one study's conversations or utterances.
On the lists themselves, the sidebar filters are:

- **Conversations:** study, condition, bot, start date (presets, or a
  **date range** with a from and a to date, both included), and session health
  (no bot reply, two or fewer messages, no survey answers)
- **Utterances:** flagged by moderation, date range, study, condition, speaker
  and moderation category

The search box on Conversations takes an exact conversation ID or the start of
a participant ID. Dates are in UTC.

SQL queries
-----------

For questions the lists and filters cannot answer, write SQL in the browser at
``https://<your-domain>/api/admin/explorer/``. It is open to the **Data
viewer** role and to superusers.

You can run a query, save it for later and download the result as CSV (with
the formula escaping described in :doc:`exporting`) or JSON.

The page reads six tables: conversations, utterances, keystrokes, survey
responses, bots and personas (``chatbot_conversation``, ``chatbot_utterance``,
``chatbot_keystroke``, ``chatbot_surveyresponse``, ``chatbot_bot``,
``chatbot_persona``). The database refuses any other table. :doc:`schema`
describes the tables.

The page is read-only: a query cannot add, edit or delete anything.

Saved queries and the log are shared. Everyone who can open the page sees
every saved query and the SQL text of every query that was run, with who ran
it. They do not see the results.

Superusers have a second connection, ``explorer_all_tables``, in the
connection list of the page. It reads every table. For anyone else it is
refused, also when they open a query a superuser saved on it.

To use your own SQL tool instead (a VS Code extension, DBeaver, R or Python),
open **Database access** in the admin. It is listed for people an
administrator has given the "Can connect to the database with their own SQL
tool" permission, on deployments that have a database bastion. Paste your SSH
public key, check the address you connect from and save: the page shows the
connection details and, once, the password of a personal read-only database
login. That login can read only the participant-data tables you may export.
Your key and address are accepted for 30 days; save again to renew, ask for a
new password if you lose it, or remove your access when you are done. Access
ends when the 30 days run out or an administrator takes the permission away:
your key is refused at once, and your address and database login are removed
within about 15 minutes.

Export options
--------------

Download one study as a zip of CSV files from the Studies page, or use the
**Export** button on a list to export the rows it currently shows. See
:doc:`exporting`.
