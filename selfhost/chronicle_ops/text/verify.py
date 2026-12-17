"""Messages of chronicle verify (chronicle_ops/verify.py) and of selfhost/verify-config.sh.

A verify check prints one line: ✔ when the check passed, ✖ when the check failed, ▲ for a warning.
Under a failed check, the technical line starts with FAIL followed by the check's own technical text:
chronicle_ops.verify.failed_checks reads that line, and an update compares the text with the checks
that failed before the update, so the technical text never changes."""
from . import define, COPY, SEND_IT  # noqa: F401

RUN_AGAIN = ("Run the check again:", "chronicle verify")

# ------------------------------------------------------------------------------- headings
define("verify.heading.public", "Public addresses that phones use ([b]{public_host}[/])", form="heading")
define("verify.heading.dashboard-hidden", "Dashboard addresses that the public address must refuse", form="heading")
define("verify.heading.internal", "The private dashboard address ([b]{internal_host}[/])", form="heading")
define("verify.heading.mobile", "What phones can reach before joining a study", form="heading")
define("verify.heading.rate-limit", "Protection against too many requests", form="heading")
define("verify.heading.backups", "The backup folder [file]{folder}[/]", form="heading")
define("verify.heading.encryption", "Encryption of the stored study data", form="heading")
define("verify.heading.redirect", "Forwarding from the plain-web address of [b]{public_host}[/]", form="heading")

# ------------------------------------------------------------- public and hidden addresses
define("verify.route.ready.ok", "The public address answers the health check", form="line")
define("verify.route.ready.fail", "The public address did not answer the health check as expected", form="line")
define("verify.route.page.ok", "The public address shows the Chronicle web page", form="line")
define("verify.route.page.fail", "The public address did not show the Chronicle web page", form="line")
define("verify.route.page-files.ok", "The public address sends the files of the Chronicle web page", form="line")
define("verify.route.page-files.fail", "The public address did not send the files of the Chronicle web page",
       form="line")
define("verify.route.survey.ok", "The public address shows the participant survey page", form="line")
define("verify.route.survey.fail", "The public address did not show the participant survey page", form="line")
define("verify.route.retired.ok", "The public address refuses the retired address [code]{path}[/]", form="line")
define("verify.route.retired.fail", "The public address did not refuse the retired address [code]{path}[/]",
       form="line")
define("verify.route.backend.ok", "The public address refuses the internal server address [code]{path}[/]",
       form="line")
define("verify.route.backend.fail",
       "The public address did not refuse the internal server address [code]{path}[/]", form="line")
define("verify.route.private-file.ok", "The public address refuses the private settings file [code]{path}[/]",
       form="line")
define("verify.route.private-file.fail",
       "The public address did not refuse the private settings file [code]{path}[/]", form="line")
define("verify.route.dashboard-hidden.ok", "The public address refuses the dashboard address [code]{path}[/]",
       form="line")
define("verify.route.dashboard-hidden.fail",
       "The public address did not refuse the dashboard address [code]{path}[/]", form="line")
define("verify.route.lb-health.ok",
       "The public address answers through the load balancer, with a certificate that phones trust", form="line")
define("verify.route.lb-health.fail",
       "The public address did not answer through the load balancer with a certificate that phones trust",
       form="line")
define("verify.route.lb-page.ok", "The load balancer sends the files of the Chronicle web page", form="line")
define("verify.route.lb-page.fail", "The load balancer did not send the files of the Chronicle web page",
       form="line")
define("verify.route.other.ok", "The public address answers [code]{path}[/] as expected", form="line")
define("verify.route.other.fail", "The public address did not answer [code]{path}[/] as expected", form="line")
define("verify.route.unproven",
       "Chronicle could not confirm the answer for [code]{path}[/], because the server asked for fewer requests",
       form="line", steps=(("Wait a minute, then run the check again:", "chronicle verify"),))

# ------------------------------------------------------------------ private dashboard address
define("verify.internal.https.ok", "The private dashboard address uses an encrypted connection", form="line")
define("verify.internal.https.fail", "The private dashboard address did not answer over an encrypted connection",
       form="line")
define("verify.internal.outside-allowlist", "This computer is not on the list of computers that may open the dashboard",
       form="line",
       lead=("The checks of the dashboard sign-in need a computer on that list. Run the same check from a "
             "computer on the list.",))
define("verify.internal.allowlist.ok", "The dashboard refused this computer, which is not on the list", form="line")
define("verify.internal.session.ok", "The dashboard refuses requests without a sign-in", form="line")
define("verify.internal.session.exposed", "The dashboard answered a request without a sign-in", form="line")
define("verify.internal.session.unproven", "Chronicle could not confirm that the dashboard refuses requests without "
       "a sign-in", form="line")
define("verify.internal.wrong-password.ok", "The dashboard refuses a wrong password", form="line")
define("verify.internal.wrong-password.exposed", "The dashboard let a wrong password sign in", form="line")
define("verify.internal.wrong-password.unproven", "Chronicle could not confirm that the dashboard refuses a wrong "
       "password", form="line")
define("verify.internal.sign-in-address.ok", "The dashboard address is on the list of addresses where sign-in works",
       form="line")
define("verify.internal.sign-in-address.fail",
       "Signing in to the dashboard at [b]{internal_host}[/] cannot finish", form="line",
       lead=("The address is missing from the list of addresses where sign-in works.",),
       steps=(("Add the address to the setting [code]DASHBOARD_ORIGINS[/] in [file]{env}[/]. Then restart "
               "Chronicle:", "chronicle up"),))
define("verify.internal.sign-in.ok", "Signing in with the dashboard password works", form="line")
define("verify.internal.sign-in.fail", "Signing in with the dashboard password did not work", form="line")
define("verify.internal.password-not-checked", "The check did not try the dashboard password", form="line",
       steps=(("To also check signing in with the dashboard password, run:", "chronicle verify --dashboard-password"),))

# ------------------------------------------------------------------------------ phones
define("verify.mobile.reviewer-page.ok", "The app store reviewer page opens without a sign-in", form="line")
define("verify.mobile.reviewer-page.fail", "The app store reviewer page did not open", form="line")
define("verify.mobile.settings.ok", "The public address for {platform} collection settings answers as expected", form="line")
define("verify.mobile.settings.fail", "The public address for {platform} collection settings did not answer as expected",
       form="line")
define("verify.mobile.join.ok", "Joining a study without a one-time code is refused", form="line")
define("verify.mobile.join.exposed", "Joining a study without a one-time code was allowed", form="line")
define("verify.mobile.join.unproven", "Chronicle could not confirm that joining a study needs a one-time code",
       form="line")
define("verify.mobile.reviewer.ok", "The app store reviewer sign-in refuses requests without the reviewer credential",
       form="line")
define("verify.mobile.reviewer.exposed", "The app store reviewer sign-in allowed a request without the reviewer "
       "credential", form="line")
define("verify.mobile.reviewer.unproven", "Chronicle could not confirm that the app store reviewer sign-in needs the "
       "reviewer credential", form="line")
define("verify.mobile.canary", "Joining a test phone and sending test data are checked in the release test, not "
       "on this server", form="line")

# ----------------------------------------------------------------------- too many requests
define("verify.rate.ok", "Too many requests to the study joining address are refused", form="line")
define("verify.rate.never-refused", "The server never refused {count} requests sent in a short time", form="line",
       lead=("Without that limit, one phone or one attacker could slow the server for all participants.",))
define("verify.rate.unproven", "This computer could not send requests fast enough to test the limit",
       form="line", steps=(("Run the check again when this computer is less busy:", "chronicle verify"),))

# ------------------------------------------------------------------------- access limits
define("verify.privileges.ok", "The records of changes and restores keep the limits on who may change the records",
       form="line")
define("verify.privileges.violation", "The limits on who may change the records of changes and restores are "
       "missing", form="line",
       lead=("To keep a true record, you need the limits back. A backup that kept the limits can restore the "
             "limits.",))
define("verify.privileges.unavailable", "Chronicle could not check who may change the records of changes and "
       "restores", form="line", steps=(("Check that Chronicle is running, then run the check again:",
                                         "chronicle status"),))

# ------------------------------------------------------------------------------- backups
define("verify.backups.private.ok", "The backup folder's permissions limit access to the folder's owner", form="line")
define("verify.backups.private.fail", "The backup folder [file]{folder}[/] needs different permissions",
       form="line",
       lead=("The backups hold the study's data. The account that owns the folder needs access, and access "
             "for other accounts could expose the backups.",),
       steps=(("Give access to the account that owns the folder:", "chmod 700 {folder_command}"),))
define("verify.backups.changeable.ok", "This account can change every folder of backups, so old backups can be "
       "removed without administrator rights", form="line")
define("verify.backups.changeable.fail", "This account cannot change {count} folders of backups in [file]{folder}[/]",
       form="line",
       lead=("Old backups in those folders could then be removed only with administrator rights.",))
define("verify.backups.unreadable", "Chronicle could not read the settings of the backup folder [file]{folder}[/]",
       form="line")
define("verify.backup.tested.ok", "Chronicle found a recent backup that passed the restore test", form="line")
define("verify.backup.tested.fail", "Chronicle could not confirm a recent backup passed the restore test", form="line",
       steps=(("Look at the messages of the backup service:", "chronicle logs db-backup"),))
define("verify.backup.none", "No backup exists yet", form="line",
       lead=("If the encryption key of the study's data could not be found, the study could be restored only "
             "from a backup.",),
       steps=(("Make a backup now:", "chronicle backup"),))
define("verify.backup.bad-file", "Chronicle could not read the backup file [file]{file}[/]", form="line")
define("verify.backup.exists", "A backup exists that [cmd]chronicle restore[/] can restore", form="line")

# --------------------------------------------------------------------- encrypted storage
WAIVER_STEPS = (
    "Turn on encryption for the storage that holds the folder. Your IT contact can do this.",
    "Or, if your institution has reviewed and approved storage without encryption, write the reference of "
    "that approval in the setting [code]BACKUP_STORAGE_ENCRYPTION_WAIVER[/] in [file]{env}[/].",
)
define("verify.backup-storage.encrypted", "The backup folder is on encrypted storage", form="line")
define("verify.backup-storage.waiver", "The backup folder is on storage that your institution approved without "
       "encryption", form="line",
       lead=("The setting [code]BACKUP_STORAGE_ENCRYPTION_WAIVER[/] holds the reference of that approval. Check that "
             "the approval is still valid.",))
define("verify.backup-storage.unconfirmed", "Chronicle could not confirm that the backup folder [file]{folder}[/] "
       "is on encrypted storage", form="line",
       lead=("To protect the participants' data, you need encrypted storage for the backup folder, or an "
             "approval from your institution.",),
       steps=WAIVER_STEPS)
define("verify.database-storage.encrypted", "The study's data is on encrypted storage", form="line")
define("verify.database-storage.waiver", "The study's data is on storage that your institution approved without "
       "encryption", form="line",
       lead=("The setting [code]BACKUP_STORAGE_ENCRYPTION_WAIVER[/] holds the reference of that approval. Check that "
             "the approval is still valid.",))
define("verify.database-storage.unconfirmed", "Chronicle could not confirm that the study's data in [file]{folder}[/] "
       "is on encrypted storage", form="line",
       lead=("To protect the participants' data, you need encrypted storage for the study's data, or an "
             "approval from your institution.",),
       steps=WAIVER_STEPS)
define("verify.database-storage.not-found", "Chronicle could not find where the study's data is stored, so the "
       "encryption of that storage is not confirmed", form="line",
       lead=("To protect the participants' data, you need encrypted storage for the study's data, or an "
             "approval from your institution.",),
       steps=(("Start Chronicle, then run the check again:", "chronicle up"),
              "Or, if your institution has reviewed and approved storage without encryption, write the reference "
              "of that approval in the setting [code]BACKUP_STORAGE_ENCRYPTION_WAIVER[/] in [file]{env}[/]."))

# ---------------------------------------------------------------------- encryption at rest
define("verify.encryption.all", "Every table of the study's data is stored encrypted ({count} tables)", form="line")
define("verify.encryption.plain", "{count} tables of the study's data are stored without encryption", form="line")
define("verify.encryption.none-found", "No encrypted tables of the study's data were found", form="line",
       lead=("The study's data store may not have finished starting the first time.",),
       steps=(("Look at the messages of the data store:", "chronicle logs postgres"),))
define("verify.encryption.unchecked", "Chronicle could not check which tables of the study's data are encrypted",
       form="line", steps=(("Check that Chronicle is running, then run the check again:", "chronicle status"),))
define("verify.encryption.key-copy.ok", "The backup folder holds a copy of the encryption key", form="line")
define("verify.encryption.key-copy.fail", "The backup folder has no usable copy of the encryption key", form="line",
       steps=(("Look at the messages of the backup service:", "chronicle logs db-backup"),))

# --------------------------------------------------------------------- forwarding and networks
define("verify.redirect.ok", "The plain-web address forwards to the secure address", form="line")
define("verify.redirect.fail", "The plain-web address does not forward to the secure health address", form="line",
       lead=("The load balancer needs to forward plain-web requests to the same address with [b]https[/].",))
define("verify.network.ok", "The private networks inside Chronicle match the settings", form="line")
define("verify.network.fail", "The private networks inside Chronicle differ from the settings", form="line",
       steps=(("Restart Chronicle with the settings:", "chronicle up"),))
define("verify.network.no-setting", "The setting [code]CHRONICLE_CORE_PREFIX[/] is missing", form="line",
       steps=(("Answer the setup questions again. Setup keeps every answer that is already saved:",
               "chronicle setup"),))
define("verify.network.unreadable", "Chronicle could not read the private networks", form="line",
       steps=(("Start Chronicle, then run the check again:", "chronicle up"),))

define("verify.already-failing", "This check also failed before the update, so the update goes on", form="line")

# ------------------------------------------------------------------------------- results
define(
    "verify.passed", "Chronicle completed the checks", state="ok",
    lead=("Review any items marked ▲ above.",),
)
define(
    "verify.passed.behind-proxy", "Chronicle completed the checks", state="ok",
    lead=("Review any items marked ▲ above.",
          "These checks ran from this computer. Phones and the study team may reach the server by other routes."),
    steps=("Join a test phone to a test study from the mobile network that participants use.",
           "Sign in to the dashboard from a computer of the study team."),
)
define(
    "verify.failed", "Some checks did not pass", state="action",
    lead=("To finish the check, you need to fix each item marked ✖ above.",),
    steps=("Read each item marked ✖ above. The line under each item names the check that failed.",
           "Fix each item. If an item gives a command, run that command.",
           RUN_AGAIN,
           "If an item stays marked ✖, copy the lines of the check. " + COPY,
           SEND_IT),
    why=(("What the check does", "The check sends requests to the public address and to the private dashboard "
          "address, the way a phone or a browser would. Then the check compares each answer with the expected "
          "answer."),
         ("If an item stayed marked ✖", "Phones or the study team could then meet the same problem.")),
)
define(
    "verify.failed.exposure", "A protected address returned a success response", state="alarm",
    lead=("To protect the study, you need your IT security team to check the protected addresses marked ✖ above.",),
    steps=("Tell the person responsible for the study, and your institution's IT security team.",
           "Fix each item marked ✖ above.",
           RUN_AGAIN),
    why=(("What the check found", "A request without a sign-in or with a wrong password got a success response "
          "from an address that should refuse the request."),
         ("If the address gives access", "Someone who can reach the address could see or change study "
          "information without signing in.")),
)

# ------------------------------------------------------------------------ refusals of verify
define(
    "verify.password.both", "Chronicle received the dashboard password twice", state="action",
    lead=("To check the dashboard password, you need to give the password one way only.",),
    steps=(("Remove the password setting from this window:", "unset DASHBOARD_PASSWORD"),
           ("Run the check again. Chronicle asks for the password:", "chronicle verify --dashboard-password")),
    why=(("Why one way only", "Chronicle cannot tell which of two passwords to check."),),
)
define(
    "verify.password.missing", "Chronicle received no dashboard password", state="action",
    lead=("To check the dashboard password, you need to type the password when Chronicle asks.",),
    steps=(("Run the check in a terminal window. Type the password when Chronicle asks:",
            "chronicle verify --dashboard-password"),),
    why=(("Why the check stopped", "The check reads exactly one line for the password, and that line was "
          "missing."),),
)
define(
    "verify.password.empty", "The dashboard password was empty", state="action",
    lead=("To check the dashboard password, you need to type the password when Chronicle asks.",),
    steps=(("Run the check again, and type the password:", "chronicle verify --dashboard-password"),),
    why=(("Why the check stopped", "An empty password cannot be the dashboard password, so the check would "
          "prove nothing."),),
)
define(
    "verify.settings-changed", "The settings changed while the check was starting", state="action",
    lead=("To check this server, you need settings that stay the same during the check.",),
    steps=(RUN_AGAIN,),
    why=(("Why the check stopped", "Another Chronicle command changed the settings at the same time. A check of "
          "settings that change would prove nothing."),),
)

# --------------------------------------------------------------- space for backups (setup, check)
define("verify.footprint.no-retention", "How long to keep backups is not chosen yet", state="action", form="line",
       steps=(("Answer the setup questions again. Setup keeps every answer that is already saved:",
               "chronicle setup"),))
define("verify.footprint.no-backup", "No backup exists yet, so the space that backups need is not known yet",
       form="line", lead=("Chronicle estimates the space after the first backup.",))
define("verify.footprint.unmeasured", "Chronicle could not measure the free space for backups", state="action",
       form="line", lead=("Check that this account can open the backup folder.",))
define("verify.footprint.fits", "The backup folder has room for the backups that Chronicle keeps", state="ok",
       form="line",
       lead=("The backups need about {need} in all. The backup folder has {free} free, and Chronicle keeps {reserve} "
             "of that free.",))
define("verify.footprint.fits-each", "The backup folder has room for the next backup", state="ok", form="line",
       lead=("The settings keep every backup, so each backup adds about {each}. The backup folder has {free} free, "
             "and Chronicle keeps {reserve} of that free.",))
define("verify.footprint.short", "The backup folder may not have room for the backups that Chronicle keeps",
       state="action", form="line",
       lead=("The backups need about {need} more. The backup folder has {free} free, and Chronicle keeps {reserve} "
             "of that free.",),
       steps=(("Keep backups for a shorter time. Setup asks how long:", "chronicle setup"),
              "Or ask your IT contact for more storage space for the backup folder."))
define("verify.footprint.short-each", "The backup folder may not have room for the next backup", state="action",
       form="line",
       lead=("The settings keep every backup, so each backup adds about {each}. The backup folder has {free} free, "
             "and Chronicle keeps {reserve} of that free.",),
       steps=(("Keep backups for a shorter time. Setup asks how long:", "chronicle setup"),
              "Or ask your IT contact for more storage space for the backup folder."))

# ------------------------------------------------------------------------ verify-config.sh
define(
    "verify.config.passed", "The Chronicle files of this release agree with each other", state="ok",
    lead=("Every setting that Chronicle documents reaches the service that uses the setting.",),
)
define(
    "verify.config.failed", "Some Chronicle files of this release do not agree with each other", state="action",
    lead=("To start Chronicle safely, you need the files of the release as the release shipped.",),
    steps=("Read each item marked ✖ above. The line under each item names the files.",
           "If someone edited a file in [file]{folder}[/], undo that edit.",
           ("Run the check again:", "{folder}/verify-config.sh"),
           "If an item stays marked ✖, copy the lines of the check. " + COPY,
           SEND_IT),
    why=(("What the check does", "The check compares the files of the release with each other, for example that "
          "each documented setting reaches the service that uses the setting."),
         ("If a file stayed different", "A setting could then have no effect, or a service could start without a "
          "protection that the release expects.")),
)
