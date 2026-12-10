Connecting your own SQL tool
============================

Use this when the admin pages and the exports are not enough and you want to
write SQL in your own tool (a VS Code extension, DBeaver, R, Python). The
connection is read-only and shows only the participant-data tables you may
export. To write SQL in the browser instead, see :doc:`viewing`.

Before you start
----------------

- An administrator gives you the "Can connect to the database with their own
  SQL tool" permission.
- You have an SSH key. To make one, run ``ssh-keygen -t ed25519`` in a
  terminal and press Enter at each question.

Steps
-----

1. Sign in to the admin and open **Database access**.
2. Paste your public key (the content of ``~/.ssh/id_ed25519.pub``), check
   the address shown, and press **Save**.
3. Copy the password. The page shows it once.
4. In your tool, make a new **MySQL** connection and turn on its **SSH
   tunnel** option. Copy each value from "Connection details" on the page:
   the SSH host and user, your private key file, then the database host,
   port, name, username and password.
5. Turn on **SSL** in the tool, and connect.

If your tool has no SSH tunnel option, open the tunnel in a terminal and
leave it open. Then connect the tool to host ``127.0.0.1``, port ``3307``:

.. code-block:: sh

   ssh -N -L 3307:<database host>:3306 tunnel@<SSH host>

If it does not connect
----------------------

- **"RSA public key is not available client side":** SSL is off. Turn it on,
  or set ``allowPublicKeyRetrieval`` to ``true`` in the tool's advanced
  options.
- **The SSH connection times out:** your address changed (another network, a
  VPN). Open the page and save again.
- **"Permission denied (publickey)":** the tool uses another key than the one
  you pasted, or your 30 days ran out. Save again to renew.

A first query
-------------

.. code-block:: sql

   SELECT COUNT(*) FROM chatbot_conversation;

:doc:`schema` lists the tables and columns. A heavy query competes with live
chats on the same database, so add ``LIMIT`` while you explore.

Your access ends 30 days after you last saved. Remove it on the same page
when you are done.
