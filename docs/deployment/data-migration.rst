Data Migration Runbook
======================

How to move the live database from the hand-built Elastic Beanstalk environment (with its EB-managed RDS instance) to the Terraform-managed stack without losing or altering study data. **Rehearse it first, end to end, on the test stack**: Deploy Infrastructure with environment ``test`` builds it on demand in the same AWS account as production, the source is a restored copy of the production database snapshot in that account (see `Rehearsal source`_), and Destroy Infrastructure removes it afterwards. Only then run it for production.

.. warning::

   During a rehearsal the test stack, and the restored copy it is fed from, hold real participant data, in the account that also holds production. Keep both private and encrypted like production, use the test stack's own API keys (never production's), and destroy the stack and delete the restored copy and the copied snapshot when the rehearsal is done.

The copy is done and proven by ``scripts/migration/dbcopy.py``. What it guarantees, each backed by a test against real database servers (``api/chatbot/tests/data_migration/``):

- It cannot write to the source. Every session it opens there is ``READ ONLY`` and the server enforces it. **Rollback is therefore always "send traffic back to the old environment".**
- ``verify`` compares schema and every row (SHA-256 per cell, in primary-key order) and exits non-zero on any difference, naming the table and the first differing key. It refuses (rather than passing) when it cannot see everything: missing privileges, unreadable routine bodies, object types it cannot compare, fewer rows hashed than ``COUNT(*)``, a source with no tables, or source and target being the same database. See `What verify does not compare`_.
- Every step has ``--dry-run`` and appends to ``<run-dir>/run.log``. Keep the run directory: it is the record of the migration. Every file the tool writes there is mode 600. A differing row is named by its key only when the key is an integer; any other key (``django_session.session_key`` is a login token) is shown as ``sha256:`` and the first 12 hex digits of its hash.

.. warning::

   **Do not terminate the old Elastic Beanstalk environment.** Its database is managed by the environment: terminating the environment can delete the database with it. Scale it down or block it; decommission only at step 14.


Facts to establish first
------------------------

Do these days before the window. Each one can stop the plan.

1. **The engines must match.** The live database is RDS MySQL 8.0 (database ``ebdb``, master user ``ebroot``); Terraform creates MySQL 8.4 (``infra/terraform/rds.tf``, database ``chatbot_db``, user ``chatbot_user``). Confirm nothing has changed::

      aws rds describe-db-instances \
        --query 'DBInstances[].[DBInstanceIdentifier,Engine,EngineVersion,AllocatedStorage]' --output table

   The tool refuses to copy between MySQL and MariaDB (they store JSON differently and share no collations, so the copy could not be proven unchanged). MySQL 8.0 into 8.4 is tested in CI (``Data migration test (mysql:8.0 to mysql:8.4)``), including the cold-start verify after a server restart. A target older than the source is refused unless ``--allow-version-downgrade`` is passed to ``preflight``.

   The database names differ and need not match: set ``MIG_SOURCE_DATABASE=ebdb`` and ``MIG_TARGET_DATABASE=chatbot_db``. The new stack's parameter group sets ``utf8mb4`` / ``utf8mb4_0900_ai_ci``, MySQL's default and what a database on live's default parameter group has. ``preflight``'s ``database_defaults`` line shows both sides; if the source differs, ``restore`` changes the target's default to match before loading.

2. **Where the tool runs: inside AWS.** In the window the copy never crosses a laptop or a tunnel (a rehearsal through an SSM port-forward stalled mid-stream for hours). The final snapshot of the old database is restored into the new stack's own VPC, and a one-off ECS Fargate task in that VPC copies it into the new database (`The in-AWS runner`_). Both databases are private; the task's security group admits nothing, and the restored copy admits only the task. The task runs ``scripts/migration/runner.py``, which gives every step a time limit and retries only a timeout. The workstation path (two port-forwards) remains as a `Fallback: from a workstation`_ only.

3. **Uploaded files are not in the database.** Voice audio, avatars and uploads live in the S3 bucket named by ``AWS_BUCKET_NAME`` (production: ``bot-avatar.wwbp.org``, staging: ``dev.bot-avatar.wwbp.org``); the new stack has its own bucket (``<prefix>-data``). The database stores **keys relative to the bucket, never URLs**: ``chatbot_avatar.participant_avatar`` and ``chatbot_avatar.chatbot_avatar`` hold a key under ``avatar/`` (with or without the ``avatar/`` prefix; presigned URLs are made when a page is shown), and ``chatbot_utterance.audio_file`` holds ``utterance_audio/<name>`` (Django's S3 storage). So the cutover copies the objects **under the same keys** (step 9) and rewrites nothing. Confirm no row holds an absolute URL or the old bucket name; every count must be 0::

      SELECT 'participant_avatar', COUNT(*) FROM chatbot_avatar
        WHERE participant_avatar LIKE '%://%' OR participant_avatar LIKE '%bot-avatar%'
      UNION ALL SELECT 'chatbot_avatar', COUNT(*) FROM chatbot_avatar
        WHERE chatbot_avatar LIKE '%://%' OR chatbot_avatar LIKE '%bot-avatar%'
      UNION ALL SELECT 'audio_file', COUNT(*) FROM chatbot_utterance
        WHERE audio_file LIKE '%://%' OR audio_file LIKE '%bot-avatar%';

   ``grep -c 'bot-avatar\.wwbp\.org' <run-dir>/dump.sql`` on a dump checks every other column too; the in-AWS run's dump dies with its task, so grep a dump made before the window through the `Fallback: from a workstation`_ (then delete it) (a prompt or setting that names the bucket); it must print 0, or each hit must be rewritten by hand. Save the keys the database refers to as ``db.keys``, one per line, for step 9 (connection options as for the source database)::

      mariadb -N -B -e "
        SELECT audio_file FROM chatbot_utterance WHERE audio_file <> ''
        UNION SELECT IF(k LIKE 'avatar/%', k, CONCAT('avatar/', k)) FROM (
          SELECT participant_avatar AS k FROM chatbot_avatar
          UNION SELECT chatbot_avatar FROM chatbot_avatar) a
        WHERE k <> ''" <database> > db.keys

   ``CHATBOT_CONTROL_IMAGE`` (an environment variable, not a row) is also a key (``avatar/chatbot_control.png``) and is copied with the rest.

   Production has no ``AWS_BUCKET_NAME`` set today, so uploads there may have been failing: expect few or no avatar and audio objects in ``bot-avatar.wwbp.org`` (one, ``avatar/chatbot_control.png``, in November 2026) and rows whose files never reached S3. Those rows point at nothing before and after the cutover.

   **The new bucket only accepts browser uploads from the site's own origin** (CORS, ``infra/terraform/s3.tf``): ``https://<domain_name>``, or the CloudFront URL when ``domain_name`` is empty. Set ``domain_name`` to the public name (``bot.wwbp.org`` for production) before step 11, or participants' photo uploads fail after the switch.

4. **The app has no maintenance or read-only mode.** Taking it offline means stopping requests from reaching it (step 4).

5. **Same code on both sides.** Deploy the same git tag to the old and new environments before the window, so starting the new app applies no new migrations to the copy.

6. **The old database runs the default parameter group.** The restored copy gets a ``mysql8.0`` group with no parameters set, which is that default::

      aws rds describe-db-instances --db-instance-identifier <old-db-id> \
        --query 'DBInstances[0].DBParameterGroups'          # must name default.mysql8.0

   If it names another group, copy its parameters into ``aws_db_parameter_group.migration_source`` (``infra/terraform/migration.tf``) first.


The in-AWS runner
-----------------

With ``migration_window = true`` in ``infra/terraform/environments/<environment>.tfvars``, together with this attempt's ``migration_source_snapshot`` (``<prefix>-<environment>-migration-source-YYYYMMDD-HHMM``, UTC) and ``migration_freeze_time`` (when the old app went offline, step 4, e.g. ``2026-12-01T10:00:00Z``), an apply of the stack (``infra/terraform/migration.tf``) adds, and turning it off again removes:

- ``<prefix>-<environment>-migration-source``: that snapshot (an administrator makes it, step 5) restored **private and encrypted** into the stack's database subnets. The plan refuses a snapshot that is not encrypted or was taken before the freeze time, so a retried window can never restore an earlier attempt's snapshot. The new app is held at **0 instances** while the window is open (a running app writes to the database, and its start runs ``migrate``). The restored copy runs MySQL 8.0 as the old database, no minor upgrade, no backups, deleted without a final snapshot. RDS replaces its master password with one it keeps in Secrets Manager.
- Its security group, which admits MySQL from the runner's security group only; the runner's group, which admits nothing and reaches only the two databases (3306) and the internet on 443 only (the stack has no VPC endpoints: ECS fetches the secrets and ships the log over HTTPS, and the task fetches Debian's packages and the two scripts); and a rule letting the runner reach the new database.
- The log group ``/aws/elasticbeanstalk/<prefix>-<environment>-migration-runner`` and the task's execution role, which may read exactly the two databases' RDS-managed secrets and write that log group. ECS injects the credentials into the task's environment; they are never in arguments or logs. The task has **no task role**: nothing inside it can call AWS.
- ``terraform output migration_runner``: the task definition, the network configuration and the log group name.

Terraform does not register or run the task: an administrator does, from that output. The apply roles have no ECS permissions (they would need ``ecs:DescribeTaskDefinition`` on every task definition in the shared account), and no workflow can start a task that reads study data.

The task installs the MariaDB client, at a pinned version and over HTTPS, into Debian's ``python:3.12`` image pinned by digest (the client CI's tests use), downloads ``dbcopy.py`` and ``runner.py`` from GitHub at ``migration_code_ref`` (default ``main``), and **refuses to run (exit 2) unless both match the SHA-256 of the checkout the stack was applied from**. Its disk (100 GiB) holds ``dump.sql`` and disappears with the task; the runner prints ``run.log`` and the reports into the task's log instead. ``runner.py`` commands:

- ``check``: ``preflight --allow-non-empty-target`` (reads both sides).
- ``copy``: ``preflight --require-quiesced``, ``snapshot-check``, ``dump``, ``restore``, ``verify``, in one run directory.
- ``sql source|target "<SQL>"``: one SQL text, read-only on the source; it prints **only how many rows came back**, never their contents (the log is CloudWatch's), so write checks as "returns no rows".

Every step gets ``--timeout`` seconds (default 3600); then it and its database clients are stopped. **Only a timeout is retried**, up to ``--retries`` more times (default 2): exit ``1`` is a finding (``verify``'s ``1`` is a real difference) and ``2`` a refusal, so neither is ever repeated. Before a restore is retried, ``reset-target`` empties the partial load (it refuses unless that is safe). The task's exit code is the runner's: ``0`` everything passed; ``1`` or ``2`` as dbcopy's, of the first step that did not succeed; ``124`` a step still timed out on its last attempt. The log ends with ``RUNNER OK`` or ``RUNNER FAILED``. Before the runner starts, the task's own script can fail too: ``100`` is apt (for example, Debian replaced the pinned client: update the pin in ``migration.tf``), ``2`` a script whose SHA-256 does not match. **Anything but exactly 0 means stop.**

Set up once in the window (after step 5's apply), as an administrator, in ``infra/terraform`` initialised with the environment's state (README)::

   P=<prefix>-<environment>                      # e.g. chatbotlab-production
   terraform output -json migration_runner > runner.json
   aws ecs create-cluster --cluster-name $P-migration \
     --tags key=Project,value=<prefix> key=Environment,value=<environment>
   TD=$(aws ecs register-task-definition --cli-input-json "$(jq -r .task_definition runner.json)" \
          --query taskDefinition.taskDefinitionArn --output text)

   # run <runner arguments>: start the task, wait for it (up to 12 hours),
   # print how it ended; succeeds only if the task exited with exactly 0.
   run() {
     T=$(aws ecs run-task --cluster $P-migration --launch-type FARGATE --task-definition "$TD" \
           --network-configuration "$(jq -r .network_configuration runner.json)" \
           --overrides "$(jq -nc '{containerOverrides: [{name: "runner", command: $ARGS.positional}]}' --args "$@")" \
           --query 'tasks[0].taskArn' --output text)
     case "$T" in arn:aws:ecs:*) echo "task $T" ;; *) echo "NOT STARTED: $T"; return 1 ;; esac
     for i in $(seq 1 72); do   # each wait gives up after 10 minutes
       aws ecs wait tasks-stopped --cluster $P-migration --tasks "$T" 2>/dev/null && break
     done
     aws ecs describe-tasks --cluster $P-migration --tasks "$T" \
       --query 'tasks[0].[lastStatus,stopCode,stoppedReason,containers[0].exitCode]' --output text
     code=$(aws ecs describe-tasks --cluster $P-migration --tasks "$T" \
              --query 'tasks[0].containers[0].exitCode' --output text)
     [ "$code" = "0" ] && echo "RUN OK" || { echo "RUN FAILED: exit code $code"; return 1; }
   }

   aws logs tail "$(jq -r .log_group runner.json)" --follow      # in a second terminal

``run`` must print ``RUN OK``. ``RUN FAILED: exit code None`` (with a ``stopCode`` such as ``TaskFailedToStart``) means the task never ran: read ``stoppedReason``. If the task is still ``RUNNING`` after 12 hours, ``run`` reports failure but the task goes on: wait again with ``aws ecs wait tasks-stopped``, or stop it. Closing the terminal does not stop the task; ``aws ecs stop-task`` does (the runner then stops its step and exits 2).

When the copy is proven (step 10), keep the record and remove the task::

   aws logs tail "$(jq -r .log_group runner.json)" --since 7d > migration-runs/$P-runner.log
   aws ecs deregister-task-definition --task-definition "$TD"
   aws ecs delete-task-definitions --task-definitions "$TD"
   aws ecs delete-cluster --cluster $P-migration

then merge ``migration_window = false`` and apply with ``allow_destroy`` (it deletes the restored source, the log group, the role and the security groups, and lets the new app start again), and delete this attempt's snapshot copy ``aws rds delete-db-snapshot --db-snapshot-identifier $SRC`` (keep the original, step 14).

Accounts and grants
~~~~~~~~~~~~~~~~~~~

Without these, information_schema silently hides objects and the tool would see less than there is, so it refuses instead.

- **Source** (read-only use): ``SELECT, SHOW VIEW, TRIGGER, EVENT, EXECUTE`` on the database, and ``PROCESS`` on ``*.*`` for ``preflight --require-quiesced``. Routine bodies must be readable: the account is their definer, or holds ``SHOW_ROUTINE`` (MySQL) / ``SHOW CREATE ROUTINE`` or ``SELECT`` on ``mysql.proc`` (MariaDB). ``preflight`` checks all of this (``source_privileges``). The runner uses the restored copy's master user, which has them.
- **Target**: ``ALL PRIVILEGES`` on the database (restore creates tables, triggers, routines and events), and ``PROCESS`` on ``*.*`` for ``reset-target``, which refuses while other sessions are connected and cannot see them without it. The runner uses the new database's master user.

Exit status of every dbcopy step: ``0`` succeeded; ``1`` a check or comparison found a problem; ``2`` refused, crashed or interrupted. ``run.log`` records each outcome as ``ok``, ``failed``, ``refused``, ``crashed`` or ``interrupted``.

.. note::

   **TLS.** Inside the VPC both connections stay on the stack's private network, the same trust the application has (it connects without TLS options). The runner passes passwords in ``MIG_*_PASSWORD``, so the client does not verify the server certificate.


Fallback: from a workstation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Only if the in-AWS runner cannot be used, and only through ``runner.py`` so every step has a time limit: two port-forwards (SSM or SSH) through an instance of each environment, then on a machine with Python 3.11+ and the MariaDB client (``mariadb``, ``mariadb-dump``). Credentials come from the environment or from a client option file, never from the command line, and are never logged.

.. code-block:: bash

   export MIG_SOURCE_HOST=...  MIG_SOURCE_PORT=3306  MIG_SOURCE_DATABASE=...
   export MIG_SOURCE_USER=...  MIG_SOURCE_PASSWORD=...
   export MIG_TARGET_HOST=...  MIG_TARGET_PORT=3306  MIG_TARGET_DATABASE=chatbot_db
   export MIG_TARGET_USER=chatbot_user  MIG_TARGET_PASSWORD=...
   export MIG_SNAPSHOT_ID=<the step 5 snapshot>
   python3 scripts/migration/runner.py --run-dir migration-runs/production-$(date -u +%Y%m%d) \
     --timeout 3600 --retries 2 copy

Run it under ``tmux`` or ``nohup`` on a machine that stays up; a stalled tunnel then costs one time limit and a retry, not the window. The target's password is not in Terraform: RDS keeps it in Secrets Manager. Read it into the variable without printing it (and again if RDS rotates it; it rotates every 7 days)::

   MIG_TARGET_PASSWORD=$(aws secretsmanager get-secret-value --query SecretString --output text \
     --secret-id "$(aws rds describe-db-instances --db-instance-identifier <prefix>-<environment>-database \
                     --query 'DBInstances[0].MasterUserSecret.SecretArn' --output text)" | jq -r .password)
   export MIG_TARGET_PASSWORD

Instead of ``HOST``/``PORT``/``USER``/``PASSWORD`` you may set ``MIG_SOURCE_DEFAULTS_FILE`` (and ``MIG_TARGET_DEFAULTS_FILE``) to a ``chmod 600`` client option file with a ``[client]`` section. **No other option file is read.** Every client and dump the tool starts gets ``--no-defaults``, or ``--defaults-file=<your file>`` when you set one: ``~/.my.cnf``, ``/etc/my.cnf`` and the like are ignored, because a ``safe-updates``, ``select_limit``, ``init-command`` or ``force`` there could silently cap or excuse what the tool reads. Each client is given only its own side's password.

TLS through a tunnel: MariaDB client 11.4 and later verifies the server certificate by default. Supply the RDS CA bundle in the option file (``ssl-ca=/path/to/global-bundle.pem``, from ``https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem``); through a port-forward to ``localhost`` the host name will not match, so add ``ssl-verify-server-cert=0`` and rely on the tunnel. With the password in ``MIG_*_PASSWORD`` the client turns verification off by itself: put it in the option file instead.


Rehearsal source
~~~~~~~~~~~~~~~~

The rehearsal runs the same in-AWS procedure on the test stack, from a snapshot of the live database, never from the live database itself. Everything stays in the same AWS account: no cross-account copy or share. An administrator makes the snapshot and its encrypted copy (the test role is denied the live ``awseb-e-*`` database and its snapshots); ``migration_window = true`` in ``environments/test.tfvars`` restores the copy into the test stack, **private and encrypted, like production**. The live app keeps serving: a rehearsal skips steps 4 and 11.

**During a rehearsal**, set the ``test`` GitHub Environment's deployment branches to ``main`` only. The test stack's database and the restored copy then hold real participant data, and the test role manages both (it cannot read their secrets): a ``test/*`` branch must not be able to run against them until the stack is destroyed.

.. code-block:: bash

   P=<prefix>-test
   FREEZE=$(date -u +%Y-%m-%dT%H:%M:%SZ)       # migration_freeze_time (nothing is frozen in a rehearsal)
   STAMP=$(date -u +%Y%m%d-%H%M)
   SNAP=rehearsal-snap-$STAMP
   SRC=$P-migration-source-$STAMP               # migration_source_snapshot
   aws rds create-db-snapshot --db-instance-identifier <old-db-id> --db-snapshot-identifier $SNAP
   aws rds wait db-snapshot-available --db-snapshot-identifier $SNAP
   # A restore keeps the snapshot's encryption and cannot add it: restore from
   # an encrypted copy (for an already encrypted snapshot the copy is harmless).
   aws rds copy-db-snapshot --source-db-snapshot-identifier $SNAP \
     --target-db-snapshot-identifier $SRC --kms-key-id alias/aws/rds
   aws rds wait db-snapshot-available --db-snapshot-identifier $SRC

Then merge ``migration_window = true``, ``migration_source_snapshot = "$SRC"`` and ``migration_freeze_time = "$FREEZE"`` (the values) for ``test``, apply (Deploy Infrastructure, ``test``), and continue with `The in-AWS runner`_ and steps 6 to 10. Afterwards follow step 13.

Procedure
---------

Steps 1 to 3 are preparation and can be done ahead of time. The window (app offline) is steps 4 to 12.

1. **Tag the code.**

   .. code-block:: bash

      git tag -a migration-rehearsal-start -m "Before the data migration rehearsal" <deployed-sha>
      git push origin migration-rehearsal-start

   (``migration-production-start`` for production.) Deploy that tag to the old and the new environment.

   *Gate:* do not continue unless both environments run the tagged commit.

2. **Stand up and check the new stack, then stop its app.** First create the application secret (the plan fails without it). For production, an administrator copies the live environment's ``SECRET_KEY`` and API keys into ``<prefix>-production/app``, so staff stay logged in across the switch; no value is printed or written to disk::

       aws elasticbeanstalk describe-configuration-settings \
           --application-name humanlikebot --environment-name humanlikebot-env \
           --query 'ConfigurationSettings[0].OptionSettings[?Namespace==`aws:elasticbeanstalk:application:environment`]' \
           --output json \
         | jq -c 'map({(.OptionName): .Value}) | add
                  | with_entries(select((.key | IN("SECRET_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "SURVEY_INGEST_TOKEN")) and .value != ""))' \
         | aws secretsmanager create-secret --name "<prefix>-production/app" \
             --description "ChatbotLab application secrets (JSON)" \
             --tags Key=Project,Value=<prefix> Key=Environment,Value=production \
             --secret-string file:///dev/stdin

   Check the copy by hash only; the two lines must match::

       aws elasticbeanstalk describe-configuration-settings --application-name humanlikebot --environment-name humanlikebot-env \
           --query 'ConfigurationSettings[0].OptionSettings[?OptionName==`SECRET_KEY`].Value | [0]' --output text | shasum -a 256
       aws secretsmanager get-secret-value --secret-id "<prefix>-production/app" --query SecretString --output text \
         | jq -r .SECRET_KEY | shasum -a 256

   The test stack never gets these: ``<prefix>-test/app`` holds its own keys (technical reference, "Secrets"). If the live ``SECRET_KEY`` changes before the window, copy it again (``put-secret-value``, same pipeline). Then apply Terraform, deploy, and run ``scripts/smoke.sh <new stack URL>``. On the first apply of a stack, also run ``python manage.py check_models`` on an instance, inside the app container: it makes one real call per active model, and proves that Bedrock answers through the instance role, with no static AWS keys (an ``AccessDeniedException`` there means the role's ``InvokeBedrockModels`` statement in ``infra/terraform/iam.tf`` does not cover that model). If ``check_models`` denies a model never used in this account, an admin must invoke it once to enable model access (first-call marketplace subscription); do not add ``aws-marketplace`` actions to the instance role. Then set the new environment's Auto Scaling group to 0 instances (Elastic Beanstalk console: Configuration, Capacity, min 0 and max 0).

   *Gate:* do not continue unless the smoke test passed and the new environment now has 0 instances. A running app writes to the database it is attached to.

   *Rollback:* none needed; nothing live has changed.

3. **Rehearse the read-only steps on the data.** The old database admits only the old app's servers, so this runs where the data is reachable: in the test-stack rehearsal (a snapshot of the same database, `Rehearsal source`_) with the runner's ``run check``, or before the window through the `Fallback: from a workstation`_ with ``dbcopy.py ... preflight --allow-non-empty-target``. It prints both servers' versions and character sets, the size, and every table with its row count. The target is not empty yet (the new app created its tables on first boot); that is expected here.

   *Gate:* do not continue unless every check is ``ok`` or ``warn`` apart from the expected non-empty target. Note the size and use `Timings`_ to set the time limit (``--timeout``).

   Then check for one thing ``preflight`` does not: foreign keys that reference a non-unique or partial key. MySQL 8.0 allows them; RDS MySQL 8.4 sets ``restrict_fk_on_non_standard_key=ON`` and refuses them, so the restore would fail on that table. On the **source**, connected to ``ebdb`` (with the runner: ``run sql source "<this query>"``, which prints only the number of rows)::

      SELECT f.TABLE_NAME, f.CONSTRAINT_NAME, f.REFERENCED_TABLE_NAME, f.cols
      FROM (SELECT TABLE_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME,
                   GROUP_CONCAT(REFERENCED_COLUMN_NAME ORDER BY REFERENCED_COLUMN_NAME) AS cols
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL
            GROUP BY TABLE_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME) AS f
      WHERE NOT EXISTS (
        SELECT 1
        FROM (SELECT TABLE_NAME, INDEX_NAME,
                     GROUP_CONCAT(COLUMN_NAME ORDER BY COLUMN_NAME) AS cols,
                     MAX(SUB_PART IS NOT NULL) AS partial
              FROM information_schema.STATISTICS
              WHERE TABLE_SCHEMA = DATABASE() AND NON_UNIQUE = 0
              GROUP BY TABLE_NAME, INDEX_NAME) AS u
        WHERE u.TABLE_NAME = f.REFERENCED_TABLE_NAME AND u.cols = f.cols AND NOT u.partial);

   *Gate:* do not continue unless it returns no rows. Django's foreign keys reference primary keys, so any row is a hand-made constraint: fix it on the source (or in a migration) first.

   Also open, reviewed but not merged, a pull request that sets ``migration_window = true`` in ``environments/production.tfvars`` with ``migration_source_snapshot`` and ``migration_freeze_time`` left as placeholders (filled in at step 5), and one that sets the window back to ``false`` (step 10).

4. **Take the old app offline. The window starts.** Announce it first. Scale the old environment to 0 instances (Elastic Beanstalk console: Configuration, Capacity, min 0 and max 0); the copy needs no instance of it. With no instance, nothing can connect to the old database: its security group admits only the old app servers' group (closed to the internet since 2026-11-28). Prove it for **every** security group of the old database::

      FREEZE=$(date -u +%Y-%m-%dT%H:%M:%SZ)       # migration_freeze_time
      DBSGS=$(aws rds describe-db-instances --db-instance-identifier <old-db-id> \
                --query 'DBInstances[0].VpcSecurityGroups[].VpcSecurityGroupId' --output text)
      aws ec2 describe-security-groups --group-ids $DBSGS \
        --query 'SecurityGroups[].IpPermissions[]'              # only <old-app-sg> references, no CIDR range or prefix list
      aws ec2 describe-network-interfaces --filters Name=group-id,Values=<old-app-sg> \
        --query 'length(NetworkInterfaces)'                     # must print 0, for each group the rules reference

   *Gate:* do not continue unless ``scripts/smoke.sh <old URL>`` now **fails** and the checks hold. Keep ``$FREEZE``.

   *Rollback:* scale the old environment back up. Nothing else has changed.

5. **Snapshot the old database and restore it into the new stack.** Nothing can write the old database since step 4, so the snapshot **is** the live database, by construction: this replaces comparing live and snapshot through a tunnel. Confirm no session reached it since step 4 (the maximum must be 0)::

      aws cloudwatch get-metric-statistics --namespace AWS/RDS --metric-name DatabaseConnections \
        --dimensions Name=DBInstanceIdentifier,Value=<old-db-id> --period 60 --statistics Maximum \
        --start-time $FREEZE --end-time $(date -u +%FT%TZ) --query 'max(Datapoints[].Maximum)'

   Then, as an administrator (the apply roles are denied the old database)::

      P=<prefix>-production
      STAMP=$(date -u +%Y%m%d-%H%M)
      SNAP=pre-migration-production-$STAMP
      SRC=$P-migration-source-$STAMP               # migration_source_snapshot: new for every attempt
      aws rds create-db-snapshot --db-instance-identifier <old-db-id> --db-snapshot-identifier $SNAP
      aws rds wait db-snapshot-available --db-snapshot-identifier $SNAP
      # The copy the stack restores, encrypted (a restore keeps the snapshot's
      # encryption and cannot add it).
      aws rds copy-db-snapshot --source-db-snapshot-identifier $SNAP \
        --target-db-snapshot-identifier $SRC --kms-key-id alias/aws/rds
      aws rds wait db-snapshot-available --db-snapshot-identifier $SRC

   Put ``migration_source_snapshot = "<$SRC>"`` and ``migration_freeze_time = "<$FREEZE>"`` (the values) into the ``migration_window = true`` pull request, merge it and run Deploy Infrastructure (``production``, ``apply``). The plan refuses a snapshot that is unencrypted or older than the freeze. The apply restores ``$SRC`` privately into the stack and adds the runner (`The in-AWS runner`_); expect 15 to 30 minutes. Then set up the runner (``runner.json``, the cluster, ``TD``, ``run``) as that section shows, and check that it reaches both databases::

      run check

   *Gate:* do not continue unless the metric printed 0 (or ``None``: no datapoint, no connection), the apply succeeded and ``run`` printed ``RUN OK``. ``$SNAP`` is the rollback copy and has now been restored and read: keep it (step 14). ``copy`` records ``$SRC`` with ``snapshot-check``; ``dump`` refuses without it.

   *Rollback:* see `Rollback at a glance`_ (close the window, delete ``$SRC``). Keep ``$SNAP``.

6. **Empty the new database.** It holds only what the new app created on first boot. Look at the target row counts in the ``check`` report (``preflight-report.json``, ``target.tables``, in the task's log): conversations, utterances, keystrokes and survey responses must be 0, or be test data you recognise. ``MIG_TARGET_HOST`` in ``runner.json``'s task definition must be the new database's endpoint (``<prefix>-production-database``). The new app must be down (the window holds it at 0 instances)::

      aws ec2 describe-network-interfaces \
        --filters Name=group-id,Values=$(aws ec2 describe-security-groups --filters Name=group-name,Values=$P-app-instances \
                                          --query 'SecurityGroups[0].GroupId' --output text) \
        --query 'length(NetworkInterfaces)'                     # must print 0

   Then::

      run sql target "DROP DATABASE chatbot_db; CREATE DATABASE chatbot_db"

   This is deliberately a manual step: the tool only ever empties a database it loaded itself.

   *Gate:* do not continue unless the new app has no network interface, you confirmed the endpoint is the new one, and ``run`` printed ``RUN OK``.

7. **Copy and prove it: preflight, dump, restore, verify.** One task, one run directory (``dump.sql`` lives on the task's disk and dies with it). Set ``--timeout`` per step from the rehearsal's timings, with room (at least three times the slowest step)::

      run --timeout 3600 --retries 2 copy

   ``preflight --require-quiesced`` must pass (``source_quiesced`` failing means something reaches the restored copy: stop and find it). ``dump`` writes ``dump.sql`` and its SHA-256, and prints each object's ``DEFINER``. It refuses ``ENABLE``\ d events (disable them on the source; re-enable after cutover), sequences and system-versioned tables, and ``FLOAT`` values its 6-digit text rendering would change (convert those columns to ``DOUBLE`` on the source first). ``restore`` re-checks that checksum on the bytes it feeds the client, refuses a target that is not empty, never replaces an existing table, fails on any server warning, and sets the target database's default collation to the source's. A step that outlasts its limit is stopped and run again (a restore after ``reset-target``); ``verify`` finding a difference is never repeated.

   *Gate:* do not continue unless the log shows ``verify`` printing ``IDENTICAL`` and ``RUNNER OK: copy``, and ``run`` printed ``RUN OK``. A difference is named by table and key in the log (``verify-report.json``). Exit ``124`` means a step timed out on every attempt: find why in the log before running ``copy`` again; if a restore was left behind, empty the target as in step 6 first.

   *Rollback:* see `Rollback at a glance`_. The new database can simply be left.

8. **Record the run.** Keep the task's log with the migration record (`The in-AWS runner`_, at step 10): it holds ``run.log`` and every report. Nothing else is kept: ``dump.sql`` is gone with the task.

9. **Copy the uploaded files, under the same keys.** Skip ``uploads/``: it holds participants' raw photos, which the app deletes once their avatar is made and the new bucket expires after 1 day (S3 runs expiry asynchronously and rounds to the next midnight UTC, so 24 to 48 hours in practice). Production's old bucket has the same rule; the staging bucket ``dev.bot-avatar.wwbp.org`` has none and still holds old photos there. Copying them would only carry them over. ::

      OLD=<old-data-bucket>; NEW=<new-data-bucket>
      aws s3 sync s3://$OLD s3://$NEW --exclude 'uploads/*'
      for b in $OLD $NEW; do
        aws s3api list-objects-v2 --bucket $b --output text \
          --query 'Contents[?!starts_with(Key, `uploads/`)].[Key,Size,ETag]' | sort > $b.keys
        wc -l < $b.keys; awk -F'\t' '{s+=$2} END {print s}' $b.keys
      done
      diff $OLD.keys $NEW.keys && echo SAME

   Each line is key, size and ETag. The ETag is the MD5 of the content, except for an object uploaded or copied in parts (over 8 MB), whose ETag contains a ``-`` and can differ between the buckets with the same content: for those lines only, download the object from both buckets and compare ``shasum -a 256``.

   Then list the keys the database refers to that are missing from the new bucket, and those missing from the old one; the two lists must be the same (files that never reached S3)::

      cut -f1 $NEW.keys | sort | comm -23 <(sort -u db.keys) - > missing-new
      cut -f1 $OLD.keys | sort | comm -23 <(sort -u db.keys) - > missing-old
      diff missing-old missing-new && wc -l < missing-new

   *Gate:* do not continue unless ``diff`` prints ``SAME`` (same keys, count, sizes and checksums), or every differing line is a multipart ETag whose SHA-256 matched; and ``diff missing-old missing-new`` prints nothing.

10. **Close the window; the new app starts.** Save the task's log, remove the task definition and cluster, merge the ``migration_window = false`` pull request and apply with ``allow_destroy``, then delete ``$SRC`` (`The in-AWS runner`_, "When the copy is proven"). The apply deletes the restored copy and the runner's role, log group and security groups, and puts the new environment back to 1 or more instances (the window held it at 0). Keep ``$SNAP``. The new app already has the live ``SECRET_KEY`` (copied in step 2), so staff sessions stay valid. From this moment the new database changes (the app records logins and sessions), so ``verify`` will no longer print ``IDENTICAL``: that is why it comes first.

    *Gate:* do not continue unless ``scripts/smoke.sh <new stack URL>`` passes, and you can log in to the admin with an existing account and open a known conversation with its full transcript.

    *Rollback:* scale the new environment to 0 (console), then scale the old environment back up.

11. **Switch.** Point the public name (``dev.bot.wwbp.org``, later ``bot.wwbp.org``) at the new stack. Leave the old environment blocked, not terminated.

    A CloudFront alias can be on only one distribution at a time, and the old distribution (``E2Q6P4TGU4GOC``, ``d2ssfi5pq27xs0.cloudfront.net``, for ``bot.wwbp.org``) holds it. The order:

    0. **Before a: the shared validation record.** ACM gives ``bot.wwbp.org`` the same validation record in one account for every certificate, so the new certificate reuses the live one's (``96218d86``, used by ``E2Q6P4TGU4GOC`` and the live load balancer, renewed by ACM from about 60 days before 2027-05-31). Terraform adopts that record and must write the same value. Check, as an administrator::

          aws sts get-caller-identity --query Account          # must be 848180123498
          aws acm describe-certificate --region us-east-1 --certificate-arn <arn of 96218d86> \
            --query 'Certificate.DomainValidationOptions[0].ResourceRecord'

       The stack must be in account ``848180123498``: in another account ACM gives another value, and writing it would break the live certificate's renewal at once. After step a, ``terraform state show 'aws_route53_record.custom_domain_validation[0]'`` must show the same name and value. Terraform refuses to delete the record (``prevent_destroy``). Before reverting ``domain_name`` or destroying production, take it out of the state so it stays in the zone::

          terraform state rm 'aws_route53_record.custom_domain_validation[0]'

    a. **Ahead of the window:** ``domain_name = "bot.wwbp.org"`` in ``environments/production.tfvars`` (``cutover_dns`` stays ``false``), merged and applied. Terraform requests the certificate in us-east-1, adopts the validation record (step 0) and attaches the certificate to the new distribution, without the alias. ``https://bot.wwbp.org`` still reaches the old site. Also open a pull request that sets ``cutover_dns = true``, reviewed but not merged.

    b. **Move the alias** (an administrator: the apply roles are denied the live distribution). Needs ``cloudfront:AssociateAlias`` on the new distribution, ``cloudfront:UpdateDistribution`` on ``E2Q6P4TGU4GOC``, and ``route53:ChangeResourceRecordSets`` on the zone for the TXT record. Without downtime, with CloudFront's alias move: create a TXT record ``_bot.wwbp.org`` whose value is the **target** (new) distribution's domain (``terraform output cloudfront_domain_name``), then::

          aws cloudfront associate-alias --target-distribution-id <new distribution id> --alias bot.wwbp.org

       CloudFront takes the alias off the old distribution and serves ``bot.wwbp.org`` from the new one, whichever distribution the DNS record still names. Delete the TXT record afterwards. If ``associate-alias`` is refused, remove ``bot.wwbp.org`` from the old distribution's alternate domain names instead (the site is down until c is applied).

    c. **Merge the** ``cutover_dns = true`` **pull request and apply, immediately after b.** Run no other production apply between b and c: until c, the configuration still says the distribution has no alias, so any apply would take it off again and ``bot.wwbp.org`` would be served by neither distribution. The new distribution keeps the alias in its Terraform configuration, and the ``bot.wwbp.org`` A/AAAA records point at it (replacing the A record for ``d2ssfi5pq27xs0.cloudfront.net``). Check: ``dig +short bot.wwbp.org`` and ``scripts/smoke.sh https://bot.wwbp.org``.

    Nothing else in the zone changes: SES's DKIM, MAIL FROM and DMARC records stay as they are.

    *Rollback:* in this order, so the name always has a distribution and Terraform never deletes a record that is in use:

    1. An administrator moves the alias back. Create a TXT record ``_bot.wwbp.org`` whose value is the target, now the **old** distribution's domain ``d2ssfi5pq27xs0.cloudfront.net`` (it still carries the ``bot.wwbp.org`` certificate), then::

          aws cloudfront associate-alias --target-distribution-id E2Q6P4TGU4GOC --alias bot.wwbp.org

    2. The administrator points the records back: UPSERT the ``bot.wwbp.org`` A alias record to ``d2ssfi5pq27xs0.cloudfront.net`` and delete the AAAA record (live production never had one).
    3. Take the records out of Terraform's state, so the next apply does not delete them::

          terraform state rm 'aws_route53_record.site["A"]' 'aws_route53_record.site["AAAA"]'

    4. Set ``cutover_dns = false`` in ``environments/production.tfvars``, merge and apply (this removes only the new distribution's alias, already gone).
    5. Delete the TXT record.

    Then scale the old environment back up. **Anything participants wrote to the new database after the switch is not in the old one.** Decide before the window who makes that call and until when; after real participants have written new data, prefer fixing forward.

12. **Check the switch.** ::

       scripts/smoke.sh https://dev.bot.wwbp.org
       git tag -a migration-rehearsal-done -m "Data migration rehearsal verified" && git push origin migration-rehearsal-done

    *Gate:* smoke test passes on the public name; one test conversation works end to end and appears in the admin.

13. **Rehearsal before production.** Production is not touched until the test-stack rehearsal completed with every gate met and the timings recorded (each step's duration is in the task's log; they set production's ``--timeout``). Save the task's log and remove the task definition and cluster (`The in-AWS runner`_, "When the copy is proven"); the restored copy is in the test stack's state and goes with it. First destroy the test stack (Destroy Infrastructure, environment ``test``): every plan reads ``$SRC`` while the window is open, so deleting it first makes the destroy fail and leaves the stack, with its real data, in place. Then delete the rehearsal's snapshots by hand::

       aws rds delete-db-snapshot --db-snapshot-identifier $SRC
       aws rds delete-db-snapshot --db-snapshot-identifier $SNAP

    Then set ``migration_window = false`` in ``environments/test.tfvars`` again and set the ``test`` Environment's deployment branches back to ``main`` and ``test/*``. Keep production's own step 5 snapshot; delete only the rehearsal's.

14. **Keep the old environment** blocked (or at 0 instances) for 30 days, or one full study cycle if longer. Keep the step 5 snapshot until the study data's retention period ends. Before terminating the old environment, confirm that snapshot still exists (``dump.sql`` died with the task; after a `Fallback: from a workstation`_ run, delete it there).

    Once production runs on the new stack, the static IAM users the old environments used for Bedrock, S3 and SES are no longer needed (the new stack uses its instance role). Retire them in two steps, so a forgotten consumer shows up as a failure you can undo:

    - Deactivate, then after a week delete, the access keys of ``humanlike-chatbot-bedrock-svc`` (both old environments use it) and ``chatbot-bedrock-service`` (no known consumer). Before deleting, check ``aws iam get-access-key-last-used --access-key-id <id>``: a last-used date after the switch means something still uses the key.
    - Then delete both users (detach their managed policies and delete their inline policies first). Do this only after the old environments are terminated: they still hold ``humanlike-chatbot-bedrock-svc``'s keys and would fail on rollback without them.


Rollback at a glance
--------------------

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Point reached
     - Rollback
   * - Before step 4
     - Nothing to undo.
   * - Step 4
     - Scale the old environment back up. The old database was never written to.
   * - Steps 5 to 10
     - Stop a running task (``aws ecs stop-task``), remove the task definition and cluster, merge ``migration_window = false`` and apply with ``allow_destroy``, and delete this attempt's snapshot copy (``aws rds delete-db-snapshot --db-snapshot-identifier $SRC``). Then scale the old environment back up. A new attempt starts again at step 4, with a new freeze time and a new snapshot: the plan refuses an older one. The old database was never written to; the new app, started by closing the window, writes only to the new database, which step 6 empties next time.
   * - After step 11, no participant data yet
     - Point the name back; unblock the old environment.
   * - After step 11, with new participant data
     - Rolling back loses that data. Fix forward unless the owner decides otherwise.
   * - Old database lost or damaged at any point
     - Restore the step 5 snapshot ``$SNAP`` (its copy was restored and read in steps 5 to 7).


Timings
-------

Measured on a laptop, both servers in containers with 64 MB buffer pools:

.. list-table::
   :header-rows: 1
   :widths: 40 20 20 20

   * - Data
     - dump
     - restore
     - verify
   * - 52,000 rows, 11 MB dump (the test fixture)
     - 0.1 s
     - 0.4 s
     - 0.3 s
   * - 1.6 million rows, 283 MB dump
     - 1.9 s
     - 8.9 s
     - 2.9 s

That is about 150 MB/s dumping, 30 MB/s restoring and 550,000 rows/s verifying, on local disks. Expect small RDS instances to be several times slower, restore most of all. All three scale roughly with data size. The real database's size is not known here: step 3 reports it, and the test-stack rehearsal gives real timings on real hardware and network. RDS operations in step 5 (snapshot, encrypted copy, the apply that restores it) typically take 20 to 40 minutes together regardless of how small the database is, and are the largest part of the window. The runner's task adds a few minutes to each ``run`` (start-up, installing the client).


What verify does not compare
----------------------------

``verify`` compares: the database's default character set and collation; per table the engine, collation, row format, every column (type, nullability, default, character set, collation, extra, generation expression), every index, foreign key and ``CHECK`` constraint, and ``AUTO_INCREMENT`` (it must be **equal**: the dump carries the counter exactly, so a target that is ahead was written to or copied from a later source; the value compared is the one the next ``INSERT`` would get: ``verify`` opens each table before reading it, because after a server start, such as a snapshot restore, MySQL 8 reports the last value used, one lower, or none, for a table not yet opened); every row, byte for byte (``FLOAT`` widened to ``DOUBLE`` so all its digits count); views by definition, check option and security type; routines by type, name, parameters, return type, body and attributes; triggers; events by body, status and schedule.

It does **not** compare: table, column and index comments; partitioning; ``DEFINER`` accounts (``dump`` reports them); users, grants and server settings; anything outside the database (S3 objects, Redis, environment variables, DNS). It refuses table types other than base tables and views.

Limits
------

- MySQL to MariaDB (or the reverse) is refused.
- Triggers, procedures, events and views are copied, but they carry a ``DEFINER``: they load only if the same account name exists on the target (or the restoring account holds ``SET_USER_ID`` / ``SUPER``). ``dump`` lists each definer. The app defines none.
- ``--require-quiesced`` samples the source for a few seconds; it is a check, not a lock. ``verify`` is the proof: it fails if the source changed after the dump.
- The dump is uncompressed and needs free disk of roughly the database's data size.
- S3 objects, Redis, environment variables and DNS are outside the tool.
