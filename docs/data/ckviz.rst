Opening a Study in ckviz
========================

ckviz is a separate tool that runs on your own computer. It shows and analyses
conversations. It can download a study from ChatbotLab by itself. You set this
up once.

You need the **Data viewer** role, or a superuser account.

Steps
-----

1. Open the admin panel (``https://<your-domain>/api/admin``). Under
   **Participant data**, open **Corpus export**.
2. Press **Make a token**. The page shows your token once. Copy it now.
3. On your computer, open a terminal. Give ckviz the token:

   .. code-block:: bash

      export CHATBOTLAB_EXPORT_TOKEN='<your token>'

4. On the same page, find the line for your study. Copy it into ckviz's
   ``datasets.yaml`` file. It looks like this:

   .. code-block:: yaml

      stress: {zip_url: "https://<your-domain>/api/export/corpus.zip?study_name=stress", bearer: "${CHATBOTLAB_EXPORT_TOKEN}", sha256_header: X-Export-Sha256}

5. Start ckviz from that terminal. Pick the study in the dataset list.

ckviz downloads the study once and keeps that copy. Press **Refresh data** in
ckviz to download it again.

The token
---------

- The token is like a password. Do not share it. Do not put it in
  ``datasets.yaml``, in an email or in a chat.
- It works for 30 days. After that, make a new one on the same page.
- You have one token. A new token ends the old one.
- If you lose it, or someone else may have seen it, press **Revoke my token**
  or make a new one. The old one stops working at once.
- If you change your password, the token stops working. Make a new one.
- The token gets only what your account may export at that moment. If your
  account is deactivated or loses the role, the token gets nothing.
- Every download is in the access log, with your name and the study.

The copy on your computer holds participant data. Keep it as safe as any
other export, and follow your IRB's data management plan.

What is in the download
-----------------------

The download is a zip file with a ConvoKit corpus:

- **Conversations** keep their ``conversation_id``. Their metadata is
  ``participant_id``, ``study_name``, ``condition``, ``survey_id``,
  ``bot_name``, ``started_time`` and ``message_count``.
- **Utterances** have the text and the time (seconds since 1970, UTC). Each
  one replies to the one before it in the same conversation. Their metadata
  is ``speaker_id``, ``bot_name`` and ``moderation_category``.
- **Speakers** are participants (their ``participant_id``) and bots
  (``bot:<bot name>``).

These are the same columns as in the CSV files (see :doc:`exporting`).
Prompts, chat history, keystrokes and survey answers are not in it. Text is
exactly as typed: there is no formula escaping.

Part of a study
---------------

Add filters to the end of the address in the line:

- ``&user_group=<condition>``: one condition only
- ``&started_time_from=2026-03-01`` and ``&started_time_to=2026-03-31``:
  conversations started on these days (UTC), both days included

A very large study is built in memory before it downloads. If the download
fails, use the dates to download it in parts.

If it does not work
-------------------

.. list-table::
   :header-rows: 1
   :widths: 20 80

   * - ckviz says
     - What to do
   * - ``HTTP 401``
     - The token is wrong, expired or revoked, you changed your password,
       or ckviz did not get it. Check
       that you ran ``export`` in the terminal you start ckviz from. If
       unsure, make a new token.
   * - ``HTTP 403``
     - Your account may not export this data. Ask an administrator for the
       Data viewer role.
   * - ``HTTP 404``
     - No conversation matches the study name and the filters. Copy the line
       from the page again.
   * - ``HTTP 429``
     - Too many downloads in one minute. Wait a minute.
