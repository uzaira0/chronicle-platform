"""Messages of chronicle rotate-secret (selfhost/rotate-secret.sh, selfhost/rotation-http.sh, chronicle_ops/credentials.py)."""
from . import define, COPY, SEND_IT  # noqa: F401

# {kind} is the name the command itself uses (dashboard, jwt, internal-web, reviewer, metrics, postgres,
# postgres-app, grafana, tde), so a translation never has to name a secret in words.
HELP = ("Show the forms of this command:", "chronicle help rotate-secret")
NOTHING_CHANGED = ("What changed", "Nothing changed. Chronicle stopped before Chronicle changed any secret or setting.")
ONE_AT_A_TIME = ("Why one change at a time", "An update, a restore and a new secret each change the same settings. "
                 "If two of these changes ran together, one change could undo part of the other.")
RECOVERY_FOLDER = ("Do not delete, move or change the folder [file]{folder}[/]. The folder holds the settings from "
                   "before the change, and the recovery commands read the folder.")
RECOVER_FORWARD = ("Check that no other rotate-secret command is still running in another window. "
                   "Then finish the change with the new secret:", "chronicle rotate-secret recover --forward")
RECOVER_ROLLBACK = ("Or put back the secret from before the change. If you are not sure which command to choose, "
                    "choose this command:", "chronicle rotate-secret recover --rollback")
RUNBOOK = "The guide [file]{runbook}[/] explains both recovery commands in detail."
WHY_RECOVER = (
    ("Why Chronicle keeps the folder", "The folder is the only copy of the settings from before the change. The "
     "recovery commands use the folder to finish the change or to put back the previous secret."),
    ("Why Chronicle does not choose", "Chronicle cannot tell which secret the study team already uses. Each "
     "recovery command checks the services before Chronicle removes the folder."),
)
WHY_SECRET = ("Why the secret is not shown", "Chronicle never shows a secret on the screen, so a secret cannot "
              "end up in a screenshot or a copied log.")


def usage_error(message_id, title, need):
    define(message_id, title, state="action", lead=(need,), steps=(HELP,),
           why=(NOTHING_CHANGED, ("Why Chronicle stopped", "Chronicle does nothing with a command that Chronicle "
                                  "cannot read exactly, so a typing mistake cannot change a secret.")))


# ------------------------------------------------------------------------------- the command's forms
define(
    "rotate.usage", "chronicle rotate-secret: make a new secret for one part of Chronicle",
    lead=("Each form below makes one new secret, saves the new secret in the settings file and starts the "
          "services that use the secret again. Add [code]--yes[/] to skip the question before the change.",
          "Chronicle never takes a password or a secret on the command line and never shows a secret. The "
          "dashboard form asks for the new password without showing the password. Every other form makes a "
          "new random secret."),
    steps_title="Forms of this command",
    steps=(
        ("Choose a new dashboard password:", "chronicle rotate-secret [--yes] dashboard"),
        ("Make a new dashboard sign-in key. With [code]--revoke-sessions[/], everyone signs in again:",
         "chronicle rotate-secret [--yes] jwt [--revoke-sessions]"),
        ("Make a new key between the web service and the server:", "chronicle rotate-secret [--yes] internal-web"),
        ("Make a new key for the Google Play reviewer:", "chronicle rotate-secret [--yes] reviewer"),
        ("Make a new key for the monitoring service:", "chronicle rotate-secret [--yes] metrics"),
        ("Make a new main password for the study data store:", "chronicle rotate-secret [--yes] postgres"),
        ("Make a new password for the server's own access to the study data store:",
         "chronicle rotate-secret [--yes] postgres-app"),
        ("Make a new Grafana administrator password:", "chronicle rotate-secret [--yes] grafana"),
        ("Make a new encryption key for the stored study data:", "chronicle rotate-secret [--yes] tde"),
        ("Finish or undo a change that a computer failure stopped:",
         "chronicle rotate-secret recover --forward|--rollback [--yes]"),
    ),
    notes=("If a computer failure leaves the folder [code].chronicle-secret-rotation[/] behind, do not delete the "
           "folder. Use the recover form instead.",
           "[code]--validate[/] checks the form of the command only. [code]--validate[/] reads no setting and "
           "changes nothing."),
)

usage_error("rotate.usage-one-secret", "This command needs exactly one secret name",
            "To make a new secret, you need to name one secret, for example [code]dashboard[/] or [code]jwt[/].")
usage_error("rotate.usage-unknown-option", "This command has an unrecognized option",
            "To make a new secret, you need to use only the options that the help lists.")
usage_error("rotate.usage-unknown-secret", "This command has an unrecognized secret name",
            "To make a new secret, you need one of the secret names that the help lists.")
usage_error("rotate.usage-two-directions", "This command needs exactly one recovery direction",
            "To finish a stopped change, you need to choose one direction: [code]--forward[/] or [code]--rollback[/].")
usage_error("rotate.usage-recover-needs-direction", "The recover form needs a direction",
            "To finish a stopped change, you need to add [code]--forward[/] or [code]--rollback[/].")
usage_error("rotate.usage-direction-needs-recover", "--forward and --rollback work only with recover",
            "To finish a stopped change, you need the form [code]recover --forward[/] or [code]recover --rollback[/].")
usage_error("rotate.usage-revoke-needs-jwt", "--revoke-sessions works only with jwt",
            "To end every dashboard session, you need the form [code]jwt --revoke-sessions[/].")

define("rotate.validated", "Chronicle can run this command: rotate-secret {kind} {action}", state="ok", form="line")

# ------------------------------------------------------------------------------------- before the change
define(
    "rotate.tool-missing", "This computer has no program named {tool}", state="action",
    lead=("To make a new secret, you need the program [code]{tool}[/] on this computer.",),
    steps=("Ask your IT contact to install [code]{tool}[/] with the system's package tool.",
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ("Why the program is needed", "Chronicle uses [code]{tool}[/] to change the secret "
                           "and to check the services afterwards.")),
)
define(
    "rotate.compose-missing", "The Compose plugin is not installed on this computer", state="action",
    lead=("To make a new secret, you need the Compose plugin, the program that starts Chronicle's services.",),
    steps=("Ask your IT contact to install the Compose plugin. The Details line names the missing program.",
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED,),
)
define(
    "rotate.env-missing", "The settings file is missing or is not a plain file", state="action",
    lead=("To make a new secret, you need the settings file [file]{file}[/] that setup writes.",),
    steps=(("Run setup. Setup writes the settings file:", "chronicle setup"),
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED,),
)
define(
    "rotate.env-mode", "Other accounts on this computer can read the settings file", state="action",
    lead=("To make a new secret, you need a settings file that only your own account can read. The file "
          "[file]{file}[/] has the access setting [code]{mode}[/] and needs [code]600[/].",),
    steps=("Allow only your own account to read the file. The Details line has the command that sets this access.",
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ("Why only your account", "The settings file holds every secret of this server.")),
)
define(
    "rotate.state-missing", "The folder for Chronicle's records does not exist", state="action",
    lead=("To make a new secret, you need the folder [file]{folder}[/] that the setting "
          "[code]CHRONICLE_STATE_DIR[/] names.",),
    steps=(("Check the folder and the setting. This command lists anything to fix:", "chronicle doctor"),),
    why=(NOTHING_CHANGED,),
)
define(
    "rotate.wait-invalid", "The waiting time setting is not a whole number of seconds", state="action",
    lead=("To make a new secret, you need the setting [code]SECRET_ROTATION_WAIT_TIMEOUT_SECONDS[/] in "
          "[file]{file}[/] to be a whole number from 1 to 3600, or no setting at all.",),
    steps=("Correct the setting in the settings file, or remove the line to use 300 seconds.",
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ("What the setting does", "The setting is how long Chronicle waits for each service to "
                           "start with the new secret.")),
)
define(
    "rotate.wait-too-long", "The waiting time setting is longer than one hour", state="action",
    lead=("To make a new secret, you need the setting [code]SECRET_ROTATION_WAIT_TIMEOUT_SECONDS[/] in "
          "[file]{file}[/] to be 3600 seconds or less.",),
    steps=("Correct the setting in the settings file, or remove the line to use 300 seconds.",
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED,),
)
define(
    "rotate.confirm-needs-terminal", "This command asks a question, and nobody can answer here", state="action",
    lead=("To make a new secret without a question, you need to add [code]--yes[/] to the command.",),
    steps=("Read the guide [file]{runbook}[/] for this secret.",
           ("Then run the command with [code]--yes[/]:", "{command}")),
    why=(NOTHING_CHANGED, ("Why Chronicle asks", "A new secret restarts services and can sign people out of the "
                           "dashboard. Chronicle asks first, unless the command says [code]--yes[/].")),
)
define("rotate.cancelled", "Chronicle made no change", form="text",
       lead=("The answer was not [key]y[/], so the secret stays as before.",))
define(
    "rotate.service-not-running", "The service {service} is not running", state="action",
    lead=("To make a new secret, you need the service [code]{service}[/] to be running.",),
    steps=(("Start Chronicle:", "chronicle up"), ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ("Why the service must run", "Chronicle checks the new secret with the running "
                           "services before Chronicle keeps the new secret.")),
)

# -------------------------------------------------------------------------------- other changes running
define(
    "rotate.update-active", "An update of Chronicle is not finished", state="action",
    lead=("To change a secret, you need to finish the update first.", "The update record is in [file]{lock}[/]."),
    steps=(("Finish the update. The update record names this step:", "{recovery}"),
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ONE_AT_A_TIME),
)
define(
    "rotate.restore-active", "A restore of the study's data is not finished", state="action",
    lead=("To change a secret, you need to finish the restore first.", "The restore record is in [file]{lock}[/]."),
    steps=(("Finish the restore:", "{recovery}"), ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ONE_AT_A_TIME),
)
define(
    "rotate.rotation-active", "An earlier change of a secret is not finished", state="action",
    lead=("To make another new secret, you need to finish the earlier change first.", RUNBOOK),
    steps=(RECOVERY_FOLDER, RECOVER_FORWARD, RECOVER_ROLLBACK),
    why=WHY_RECOVER,
)
define(
    "rotate.protect-failed", "Chronicle could not make the record folder private", state="action",
    lead=("To make a new secret, you need a record folder that only your own account can open. Chronicle could "
          "not set that access on [file]{folder}[/].",),
    steps=(("Check the folder's owner. This command lists anything to fix:", "chronicle doctor"),
           ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED,),
)
define(
    "rotate.raced-update", "An update started while this command was starting", state="action",
    lead=("To change a secret, you need to wait until the update has finished.",),
    steps=("Wait for the update to finish.", ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ONE_AT_A_TIME),
)
define(
    "rotate.raced-restore", "A restore started while this command was starting", state="action",
    lead=("To change a secret, you need to wait until the restore has finished.",),
    steps=("Wait for the restore to finish.", ("Then run the same command again:", "{command}")),
    why=(NOTHING_CHANGED, ONE_AT_A_TIME),
)

# ----------------------------------------------------------------------------------------- questions
def question(message_id, title, *lead):
    define(message_id, title, form="question", lead=lead,
           keys=(("y", "Type [key]y[/] and press [key]Enter[/] to go on."),
                 ("Enter", "Press [key]Enter[/] alone to stop. Nothing changes.")))


question("rotate.confirm-jwt-revoke", "Make a new dashboard sign-in key and sign everyone out?",
         "Everyone who uses the dashboard signs in again. Use this form after a sign-in key or the settings "
         "file was exposed.")
question("rotate.confirm-jwt-keep", "Make a new dashboard sign-in key?",
         "People who are signed in stay signed in until each session ends as usual.")
question("rotate.confirm-internal-web", "Make a new key between the web service and the server?",
         "Chronicle starts the web service and the server again. Requests can pause for a moment.")
question("rotate.confirm-reviewer", "Make a new key for the Google Play reviewer?",
         "The current reviewer key stops working when the change is made. Put the new key into Play Console "
         "straight after the change.")
question("rotate.confirm-metrics-monitoring", "Make a new key for the monitoring service?",
         "Chronicle starts the server and the monitoring service again with the new key.")
question("rotate.confirm-metrics", "Make a new key for the monitoring service?",
         "Chronicle starts the server again with the new key.")
question("rotate.confirm-postgres", "Make a new [code]{kind}[/] password for the study data store?",
         "Chronicle starts every service that uses the password again. The study's services pause for a short "
         "time.")
question("rotate.confirm-grafana", "Make a new Grafana administrator password?",
         "Chronicle starts Grafana again. The new password stays only in the settings file.")
question("rotate.confirm-tde", "Make a new encryption key for the stored study data?",
         "Chronicle first makes a new backup and checks the backup. Then Chronicle switches to the new key "
         "without stopping the study's services.")
question("rotate.confirm-recover", "Finish the stopped change of the [code]{kind}[/] secret: {direction}?",
         "Check first that no other [cmd]chronicle rotate-secret[/] command is running in another window.")
question("rotate.confirm-remove-early-record", "Remove the record of a change that stopped before any secret "
         "changed?", "Check first that no other [cmd]chronicle rotate-secret[/] command is running in another "
         "window.")
question("rotate.confirm-remove-early-tde-record", "Remove the record of a key change that stopped before the new "
         "key was used?", "Check first that no other [cmd]chronicle rotate-secret[/] command is running in "
         "another window.")

define("rotate.dashboard-prompt", "Choose a new dashboard password", form="text",
       lead=("Choose a password with at least 16 characters. Your typing stays hidden. Chronicle keeps only a "
             "protected form of the password.",))
define("rotate.dashboard-password-first", "Type the new password and press [key]Enter[/].", form="text")
define("rotate.dashboard-password-again", "Type the new password again and press [key]Enter[/].", form="text")

# ------------------------------------------------------------------------------------- during the change
define("rotate.receipt", "Chronicle saved a record of this change: [file]{path}[/]", state="ok", form="line",
       lead=("The record holds no secret.",))
define("rotate.recovery-starting-service", "Chronicle is starting the service {service} for the recovery",
       form="line", lead=("Chronicle starts this one service only, without the services that depend on that service.",))
define("rotate.rollback-start", "The change did not finish. Chronicle is putting back the secret from before the "
       "change.", state="action", form="line")
define(
    "rotate.rollback-done", "Chronicle put back the secret from before the change", state="action",
    lead=("To make a new secret, you need to fix the problem that the lines above this screen name. Then run "
          "the same command again.",),
    steps=(("Run the same command again:", "{command}"),),
    why=(("What is in place now", "Chronicle uses the secret and the settings from before the change again."),
         ("Where to find the cause", "The lines above this screen show where the change stopped.")),
)
define(
    "rotate.rollback-incomplete", "Chronicle could not put back the secret from before the change", state="alarm",
    lead=("To bring Chronicle back to a known state, you need one of the two recovery commands below. "
          "Do not start or stop services until a recovery command has finished.", RUNBOOK),
    steps=(RECOVERY_FOLDER, RECOVER_FORWARD, RECOVER_ROLLBACK,
           "If a recovery command also stops, copy this screen and the screen of the recovery command. " + COPY,
           SEND_IT),
    why=WHY_RECOVER,
)
define(
    "rotate.services-failed", "A service did not become ready after the settings changed", state="action", form="line",
    lead=("Chronicle did not confirm that every service using the settings started in time.",),
)
define(
    "rotate.metrics-target-down", "The monitoring service did not reach the server after the new key",
    state="action", form="line",
    lead=("The monitoring service checked for the server until the waiting time ended.",),
)
define("rotate.anonymous-volumes-unchecked", "Chronicle could not check for storage left behind by removed "
       "services", state="action", form="line",
       lead=("The change itself is not affected. This command lists the storage to review:",),
       steps=(("", "chronicle doctor"),))

# ----------------------------------------------------------------------------------------- done
def done(message_id, title, *lead, notes=()):
    define(message_id, title, state="ok", lead=lead, notes=notes,
           why=(WHY_SECRET,) if "settings file" in " ".join(lead) else ())


done("rotate.dashboard-done", "The dashboard password is changed",
     "Everyone who uses the dashboard signs in again with the new password.",
     "Chronicle signed in with the new password to check the password.")
done("rotate.dashboard-done-unchecked", "The dashboard password is changed",
     "Everyone who uses the dashboard signs in again with the new password.",
     "This computer is not on the list of addresses that may open the dashboard, so Chronicle could not sign in "
     "to check the new password. Check the new password from a computer on that list.")
done("rotate.jwt-done-revoked", "The dashboard sign-in key is changed",
     "Everyone who uses the dashboard signs in again.")
done("rotate.jwt-done-kept", "The dashboard sign-in key is changed",
     "People who are signed in stay signed in until each session ends as usual.")
done("rotate.internal-web-done", "The key between the web service and the server is changed",
     "Chronicle started the web service and the server again with the new key.")
done("rotate.reviewer-done", "The Google Play reviewer key is changed",
     "The new key is in the settings file [file]{file}[/], in the line [code]CHRONICLE_REVIEWER_ACCESS_SECRET[/]. "
     "Open the settings file in a text editor that you trust, copy the key and put the key into Play Console. "
     "The previous key no longer works.")
done("rotate.metrics-done-monitoring", "The monitoring key is changed",
     "The monitoring service reaches the server with the new key.")
done("rotate.metrics-done", "The monitoring key is changed",
     "If another monitoring program reads the server, give that program the new key from the line "
     "[code]METRICS_PASSWORD[/] in the settings file [file]{file}[/].")
done("rotate.postgres-done", "The [code]{kind}[/] password of the study data store is changed",
     "Every service that uses the password started again and reports healthy.")
done("rotate.grafana-done", "The Grafana administrator password is changed",
     "Chronicle signed in to Grafana with the new password. The new password is only in the settings file "
     "[file]{file}[/], in the line [code]GRAFANA_ADMIN_PASSWORD[/].")
done("rotate.tde-done", "The encryption key of the stored study data is changed",
     "Chronicle made and checked a new backup first. Every table of the study is still encrypted, and the "
     "backup copy of the key file holds the new key.")
done("rotate.recovered-forward", "The stopped change of the [code]{kind}[/] secret is finished",
     "Chronicle uses the new secret. The services that use the secret report healthy.")
done("rotate.recovered-rollback", "The secret from before the stopped change is back in place",
     "Chronicle uses the [code]{kind}[/] secret from before the change again. The services that use the secret "
     "report healthy.")
done("rotate.removed-early-record", "Chronicle removed the record of the stopped change",
     "The change stopped before Chronicle changed the settings file, so no secret changed.")
done("rotate.removed-early-tde-record", "Chronicle removed the record of the stopped key change",
     "The change stopped before Chronicle used the new key, so the encryption key did not change.")

define(
    "rotate.dashboard-check-needed", "Check the dashboard password with the command below", state="action",
    form="line",
    lead=("Chronicle does not keep the dashboard password itself, so this recovery could not sign in to check "
          "the password. The command asks for the password:",),
    steps=(("", "chronicle verify --dashboard-password"),),
)

# --------------------------------------------------------------------------------------- refusals
def refusal(message_id, title, need, *steps, why=(NOTHING_CHANGED,), notes=(), state="action"):
    """A refusal screen; notes are further paragraphs after the need, before the steps."""
    define(message_id, title, state=state, lead=(need, *notes), steps=steps, why=why)


SAME_AGAIN = ("Then run the same command again:", "{command}")
DOCTOR = ("Check this computer. This command lists anything to fix:", "chronicle doctor")
AFTER_START = ("What happens next", "The lines after this screen say whether Chronicle put back the secret from "
               "before the change.")

refusal("rotate.dashboard-not-internal", "This server has no dashboard password",
        "To change the dashboard password, you need a server whose dashboard is reached through this server's "
        "private address. Setup chose a mode without a dashboard password.",
        ("Check the mode that setup chose:", "chronicle doctor"))
refusal("rotate.dashboard-origin", "The dashboard address in the settings does not use https",
        "To change the dashboard password, you need a dashboard address that uses [code]https[/].",
        ("Run setup again to correct the dashboard address:", "chronicle setup"), SAME_AGAIN)
refusal("rotate.dashboard-mismatch", "The two passwords are not the same",
        "To change the dashboard password, you need to type the same new password twice.",
        ("Run the same command again:", "{command}"))
refusal("rotate.dashboard-input-ended", "Chronicle stopped waiting for the new dashboard password",
        "To change the dashboard password, you need to type the same new password twice.",
        ("Run the same command again:", "{command}"))
refusal("rotate.dashboard-short", "The new dashboard password is shorter than 16 characters",
        "To change the dashboard password, you need a new password of at least 16 characters.",
        ("Run the same command again:", "{command}"),
        why=(NOTHING_CHANGED, ("Why 16 characters", "A long password is harder to guess.")))
refusal("rotate.dashboard-hash-failed", "Chronicle could not prepare the new password",
        "To change the dashboard password, you need the web service's program to turn the password into a "
        "stored form. That program returned nothing usable.",
        DOCTOR, SAME_AGAIN)
refusal("rotate.dashboard-sessions-failed", "Chronicle could not sign out the earlier dashboard sessions",
        "To finish the change, you need the server to accept the end of the earlier sessions.",
        DOCTOR, why=(AFTER_START,))
refusal("rotate.dashboard-api-open", "The dashboard answered without asking anyone to sign in",
        "To keep the new password, you need a dashboard that asks everyone to sign in. Chronicle stopped the "
        "change.", DOCTOR, why=(AFTER_START,), state="alarm")
refusal("rotate.dashboard-unreachable", "Chronicle could not check the dashboard with the new password",
        "To keep the new password, you need Chronicle to check dashboard sign-in over HTTPS.", DOCTOR,
        why=(AFTER_START,))
refusal("rotate.dashboard-login-failed", "The new dashboard password did not open a session",
        "To keep the new password, you need the server to accept the new password. Chronicle stopped the change.",
        DOCTOR, SAME_AGAIN, why=(AFTER_START,))
refusal("rotate.jwt-session-minutes", "The dashboard session length setting is not a whole number of minutes",
        "To make a new sign-in key, you need the setting [code]DASHBOARD_SESSION_MINUTES[/] in [file]{file}[/] to "
        "be a whole number of minutes.",
        "Correct the setting in the settings file, or remove the line to use 480 minutes.", SAME_AGAIN)
refusal("rotate.jwt-overlap", "The previous dashboard sign-in key is still in use",
        "To make another new sign-in key now, you need to sign everyone out. Otherwise you need to wait until "
        "the previous key stops working.",
        "Wait until the previous key stops working, then run the same command again. The wait is at most one "
        "dashboard session.",
        ("Or sign everyone out and make the new key now:", "chronicle rotate-secret jwt --revoke-sessions"),
        why=(NOTHING_CHANGED, ("Why Chronicle waits", "After a new key, Chronicle keeps the previous key until the "
                               "sessions that use the previous key end. Chronicle keeps only one previous key.")))
refusal("rotate.reviewer-study-unset", "The settings name no study for the Google Play reviewer",
        "To make a reviewer key, you need the setting [code]CHRONICLE_REVIEWER_STUDY_ID[/] in [file]{file}[/] to "
        "name the test study that the reviewer may open.",
        "Set the study's ID in the settings file.", SAME_AGAIN)
refusal("rotate.reviewer-participant-unset", "The settings name no participant ID for the Google Play reviewer",
        "To make a reviewer key, you need the setting [code]CHRONICLE_REVIEWER_PARTICIPANT_ID[/] in "
        "[file]{file}[/] to name a test participant ID that identifies nobody.",
        "Set the participant ID in the settings file.", SAME_AGAIN)
refusal("rotate.reviewer-scope-unchecked", "Chronicle could not check the reviewer's test study",
        "To make a reviewer key, you need the server to confirm the reviewer's test study and participant.",
        DOCTOR, SAME_AGAIN)
refusal("rotate.reviewer-scope-unavailable", "The reviewer's test study or participant is not active",
        "To make a reviewer key, you need an active test study with the enrolled test participant that the "
        "settings name.",
        "Create or start the test study and the test participant in the dashboard.", SAME_AGAIN,
        notes=("The server reported: [code]{scope}[/].",))
refusal("rotate.postgres-auth", "The current password of the study data store does not work",
        "To make a new [code]{kind}[/] password, you need the current password in the settings file to work.",
        DOCTOR, SAME_AGAIN)
refusal("rotate.postgres-rejected", "The study data store did not accept the new password after the restart",
        "To keep the new password, you need the study data store to accept the new password. Chronicle stopped "
        "the change.", DOCTOR, why=(AFTER_START,))
refusal("rotate.grafana-off", "Grafana is not part of this server",
        "To change the Grafana password, you need the monitoring services. Setup did not add the monitoring "
        "services.", ("Run setup again and choose monitoring:", "chronicle setup"))
refusal("rotate.grafana-auth", "The current Grafana administrator password does not work",
        "To change the Grafana password, you need the current password in the settings file to work.",
        DOCTOR, SAME_AGAIN, notes=("Grafana answered with the code [code]{code}[/].",))
refusal("rotate.grafana-unreachable", "Chronicle could not reach Grafana to check the password",
        "To change the Grafana password, you need Chronicle to check the password over HTTPS.", DOCTOR,
        why=(("Why Chronicle checks", "Chronicle confirms that Grafana accepts the password before keeping the change."),))
refusal("rotate.grafana-rejected", "Grafana did not accept the new password after the restart",
        "To keep the new password, you need Grafana to accept the new password. Chronicle stopped the change.",
        DOCTOR, why=(AFTER_START,), notes=("Grafana answered with the code [code]{code}[/].",))
refusal("rotate.tde-off", "Encryption of the stored study data is switched off",
        "To make a new encryption key, you need encryption of the stored study data to be on.",
        DOCTOR)
refusal("rotate.tde-needs-backups", "Backups are not part of this server",
        "To make a new encryption key, you need Chronicle's backups. Chronicle makes a backup before every new "
        "key.", ("Run setup again to add the backups:", "chronicle setup"))
refusal("rotate.tde-check-failed", "Chronicle could not confirm the encryption key",
        "To keep the new key, you need the server to report the new key and encrypted tables. The Details line "
        "names the check that did not pass.", DOCTOR, why=(AFTER_START,))
refusal("rotate.backup-failed", "Chronicle could not make the backup that comes before a new key",
        "To make a new encryption key, you need a new backup first. The Details line names the problem.",
        DOCTOR, SAME_AGAIN, why=(AFTER_START,))
refusal("rotate.backup-folder-private", "Chronicle could not make the backup folder private",
        "To make a new encryption key, you need a backup folder that only your own account can open: "
        "[file]{folder}[/].",
        "Ask your IT contact to give your account ownership of the backup folder.", SAME_AGAIN,
        why=(AFTER_START,))
refusal("rotate.service-not-started", "The service {service} did not start in time",
        "To finish the recovery, you need the service [code]{service}[/] to run. Chronicle waited {seconds} "
        "seconds.", DOCTOR, ("Then run the same recovery command again:", "{command}"),
        why=(("What is kept", "The record folder stays in place, so the same recovery command can run again."),))

# ------------------------------------------------------------------------------------------ recovery
refusal("rotate.module-unreadable", "Chronicle could not load a file it needs to change secrets",
        "To change a secret, you need a working copy of Chronicle. Chronicle could not load [file]{file}[/].",
        "Copy this screen. " + COPY, SEND_IT)
refusal("rotate.no-record", "There is no stopped change to finish",
        "To use the recover form, you need a stopped change. Chronicle found no record at [file]{folder}[/].",
        DOCTOR)
refusal("rotate.record-unreadable", "Chronicle cannot read the record of the stopped change",
        "To finish the stopped change, you need a complete record that Chronicle wrote. The Details line names "
        "the problem in [file]{folder}[/].",
        RECOVERY_FOLDER, "Copy this screen. " + COPY, SEND_IT,
        why=(("Why Chronicle stops", "Chronicle does not guess the state of a secret. A guess could leave the "
              "services with a secret that nobody has."),))
refusal("rotate.env-write-failed", "Chronicle could not save the updated settings",
        "To save the new secret, you need Chronicle to be able to update [file]{file}[/]. The Details line names "
        "the problem.", DOCTOR, why=(AFTER_START,))
refusal("rotate.env-read-failed", "Chronicle could not read {setting} from {file}",
        "To finish the stopped change, you need the setting [code]{setting}[/] exactly once in the file "
        "[file]{file}[/].",
        RECOVERY_FOLDER, "Copy this screen. " + COPY, SEND_IT, why=WHY_RECOVER)
refusal("rotate.rollback-only", "Only the rollback direction is possible for this stopped change",
        "To finish this stopped change, you need [code]--rollback[/]. The change stopped before Chronicle used the "
        "new secret, so there is no new secret to keep.",
        ("Put back the secret from before the change:", "chronicle rotate-secret recover --rollback"))
refusal("rotate.forward-impossible", "The new secret was never saved",
        "To finish this stopped change, you need [code]--rollback[/]. Then start a new change.",
        ("Put back the secret from before the change:", "chronicle rotate-secret recover --rollback"),
        ("Then make the new secret again:", "chronicle rotate-secret {kind}"),
        why=(("Why forward is not possible", "The settings still hold the secret from before the change, so "
              "there is no new secret to finish."),))
refusal("rotate.no-password-works", "Neither the new nor the previous {service} password works",
        "To find which password the service uses, you need help from your IT contact. Chronicle stopped and "
        "kept every record.",
        RECOVERY_FOLDER, "Copy this screen. " + COPY, SEND_IT,
        why=(("Why Chronicle stops", "Chronicle does not guess the state of a secret. A guess could leave the "
              "services with a secret that nobody has."),), state="alarm")
refusal("rotate.recovery-rejected", "{service} did not accept the password after the recovery",
        "To finish the recovery, you need the service to accept the password. Chronicle kept the record.",
        DOCTOR, ("Then run the same recovery command again:", "{command}"))
refusal("rotate.tde-key-unknown", "The encryption key in use matches neither saved key",
        "To find which key the study data store uses, you need help from your IT contact. Chronicle stopped and "
        "kept every record.",
        RECOVERY_FOLDER, "Copy this screen. " + COPY, SEND_IT,
        why=(("Why Chronicle stops", "Chronicle does not guess which encryption key is in use."),), state="alarm")
refusal("rotate.tde-not-switched", "The study data store did not switch to the expected key",
        "To finish the recovery, you need the study data store to use the key that the record names.",
        DOCTOR, ("Then run the same recovery command again:", "{command}"))

# ------------------------------------------------------------------------- Grafana password change answers
define("rotate.grafana-refused", "Grafana refused the sign-in for the password change", state="action",
       form="line", lead=("Check the current Grafana password, then use the recovery commands.",),
       notes=("Grafana answered with the code [code]{code}[/].",))
define("rotate.grafana-server-error", "Grafana had an error during the password change", state="action",
       form="line", lead=("Chronicle cannot tell whether the password changed. Use the recovery commands.",),
       notes=("Grafana answered with the code [code]{code}[/].",))
define("rotate.grafana-unexpected", "Grafana gave an answer that Chronicle does not expect", state="action",
       form="line", lead=("Use the recovery commands.",), notes=("Grafana answered with the code [code]{code}[/].",))
define("rotate.grafana-unconfirmed", "Chronicle could not confirm the password change with Grafana",
       state="action", form="line",
       lead=("Check that Grafana is running and reachable on this computer, then use the recovery commands.",))

# ------------------------------------------------------------------------------- settings checks (Python)
define(
    "rotate.setting-boolean", "The setting {setting} must be true or false", state="action",
    lead=("To use Chronicle, you need the setting [code]{setting}[/] in the settings file to be exactly "
          "[code]true[/] or [code]false[/].",),
    steps=("Correct the setting in the settings file.", ("Then check the settings:", "chronicle check")),
    why=(NOTHING_CHANGED,),
)
define(
    "rotate.generation-dates", "The record of when each secret was made is not readable", state="action",
    lead=("To use Chronicle, you need the setting [code]CHRONICLE_SECRET_GENERATED_AT[/] to hold a date and time "
          "with a time zone for each secret.",),
    steps=("Correct the setting in the settings file, or remove the line.",
           ("Then check the settings:", "chronicle check")),
    why=(NOTHING_CHANGED, ("What the setting is for", "Chronicle uses the dates to show how old each secret is.")),
)
define(
    "rotate.mobile-signing-retired", "The setting {setting} belongs to an older version of Chronicle",
    state="action",
    lead=("To use this version, you need a new installation. This version gives each phone a separate key when "
          "the phone enrolls, and has no shared phone key.",),
    steps=("Ask your IT contact to plan a new installation of Chronicle on this computer.",),
    why=(NOTHING_CHANGED, ("Why a new installation", "Phones enrolled with a shared key cannot use the keys of "
                           "this version.")),
)
