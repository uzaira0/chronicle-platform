"""Messages of chronicle doctor and chronicle status rows (selfhost/doctor.sh, chronicle_ops/alerts.py, chronicle_ops/services.py).

Each doctor row keeps its technical summary and action for `chronicle doctor --json` (likelyCause,
recoveryCommand); the screen shows the message chronicle_ops/doctor_view.py picks for the row, with
the row's summary on the Details line.
"""
from . import define, COPY, SEND_IT, translated  # noqa: F401

DOCTOR_AGAIN = ("Then run the check again:", "chronicle doctor")
CHECK_ONLY_HERE = ("What the check can see", "The check looks only at this computer. Files and copies kept on "
                   "other computers are outside what the check can see.")

# ----------------------------------------------------------------------------- the whole screen
define(
    "doctor.summary.ok", "Chronicle check", state="ok",
    lead=("Every check that Chronicle can make on this computer passed.",),
    notes=("The check looks only at this computer. Files and copies kept on other computers are outside what the "
           "check can see.",),
)
define(
    "doctor.summary.action", "Chronicle check: some items need your attention", state="action",
    lead=("To keep the study running, you need to fix each item marked ✖ or ▲ below, starting with ✖.",),
    steps=(
        "Fix the first item marked ✖. If no item is marked ✖, fix the first item marked ▲. Each item says what to do.",
        DOCTOR_AGAIN,
        "Repeat until the check shows ✔ ALL GOOD.",
    ),
    why=(
        ("What ✖ and ▲ mean", "✖ marks something that stops part of Chronicle from working. ▲ marks something that "
         "Chronicle can work with for now, but that needs a change."),
        CHECK_ONLY_HERE,
    ),
)
define(
    "doctor.summary.alarm", "Chronicle check: part of Chronicle has stopped", state="alarm",
    lead=("To let the study receive and keep new data again, you need to fix the items marked ✖ below, starting "
          "with the first one.",),
    steps=(
        "Fix the first item marked ✖. Each item says what to do.",
        DOCTOR_AGAIN,
        "Repeat until no item is marked ✖. Then fix the items marked ▲.",
        "If an item marked ✖ stays after the fix, copy this screen, including the Details lines. " + COPY,
        SEND_IT,
    ),
    why=(
        ("Why the ✖ items come first", "Some items marked ✖ stop the phones from sending data to Chronicle, or stop "
         "new backups. Until those items are fixed, the study would not receive or keep new data."),
        ("What ▲ means", "▲ marks something that Chronicle can work with for now, but that needs a change."),
        CHECK_ONLY_HERE,
    ),
)
define("doctor.summary.recovery", translated(
    "Protect access to the study data before restarting",
    "Protege el acceso a los datos del estudio antes de reiniciar"),
    state="alarm", steps=(
        translated("Before restarting this computer or Chronicle, you need to fix the items marked ✖ below.",
                   "Antes de reiniciar el equipo o Chronicle, corrige los problemas marcados con ✖."),
        (translated("Run the check again.", "Repite la verificación."), "chronicle doctor"),
    ), why=((
        translated("Access to the study", "Acceso al estudio"),
        translated("If a key or password is missing, Chronicle may be unable to read the study data or make new backups.",
                   "Si falta una clave o contraseña, Chronicle podría perder el acceso a los datos o no poder crear nuevas copias."),
    ),))
define("doctor.passed", "Checks that passed", form="heading")

# ------------------------------------------------------------------------------------ runtime
define("doctor.reconciliation.paused", "The automatic restart of Chronicle is paused", state="action", form="line",
       steps=(("To turn the automatic restart on again, start Chronicle:", "chronicle up"),))
define("doctor.operation-lock.preserved", "A command that changes Chronicle did not finish", state="action",
       form="line", lead=("Chronicle keeps the half-finished change until the change is finished or undone.",),
       steps=("The Details line names the command that finishes or undoes the change. Run that command.",))
define("doctor.docker.ok", "The program that runs Chronicle's services answers", state="ok", form="line")
define("doctor.docker.fail", "The program that runs Chronicle's services does not answer", state="alarm",
       form="line",
       steps=("Ask your IT contact to start the program that runs Chronicle's services. The Details line names the "
              "program.", DOCTOR_AGAIN))
define("doctor.compose.ok", "Chronicle's settings files can be read", state="ok", form="line")
define("doctor.compose.fail", "Chronicle cannot read Chronicle's settings files", state="action", form="line",
       steps=(("Show the error in the settings files:", "chronicle compose config"),
              "Correct the line that the error names, then run the check again."))
define("doctor.config-drift.ok", "The running services use the current settings", state="ok", form="line")
define("doctor.config-drift.unread", "Chronicle could not compare the running services with the settings",
       state="action", form="line",
       steps=(("Show the error in the settings files:", "chronicle compose config"),
              "Correct the line that the error names, then run the check again."))
define("doctor.config-drift.stale", "Some services still use settings from before the last change",
       state="action", form="line",
       lead=("Services: {services}.",),
       steps=(("To apply the current settings, start Chronicle again:", "chronicle up"),),
       notes=("The automatic restart keeps running services as the services are, so a change to the settings waits "
              "for this command.",))
define("doctor.public-readiness.ok", "The public HTTPS address passed its readiness check", state="ok", form="line")
define("doctor.public-readiness.fail", "The public HTTPS address did not pass its readiness check", state="alarm",
       form="line",
       steps=("The Details line names the part that did not answer. Fix that part first, using the other items in "
              "this list.", DOCTOR_AGAIN))
define("doctor.reconciliation-host.unavailable", "Chronicle cannot restart by itself on this computer",
       state="action", form="line",
       lead=("Nothing restarts Chronicle after this computer restarts, or after a service stops.",),
       steps=("Ask your IT contact to install and turn on the cron service.",
              ("Then start Chronicle, so that Chronicle sets up the automatic restart:", "chronicle up")),
       notes=("To run without the automatic restart, set [code]CHRONICLE_RECONCILE_ENABLED=false[/] in "
              "[file]{env}[/].",))
define("doctor.host-versions.ok", "The programs that run Chronicle are recent enough", state="ok", form="line")
define("doctor.host-versions.old", "A program that runs Chronicle needs an update", state="action", form="line",
       lead=("Chronicle keeps running until the update.",),
       steps=("Ask your IT contact to update the program that the Details line names.",))
define("doctor.host-versions.unread", "Chronicle could not read the versions of the programs that run Chronicle",
       state="action", form="line",
       steps=("Ask your IT contact to check the versions against the Requirements section of the Chronicle "
              "README.",))

# ------------------------------------------------------------------------------------ services
SERVICE_ROLE = {
    "postgres": "keeps the study's data",
    "backend": "receives data from the phones and runs the dashboard",
    "web": "answers the phones and the dashboard",
    "db-backup": "makes the backups",
}
define("doctor.service.ok", "[code]{service}[/] is running ({role})", state="ok", form="line")
define("doctor.service.unhealthy", "[code]{service}[/] is running but does not answer correctly ({role})",
       state="alarm", form="line",
       steps=(("Show the messages of the service:", "chronicle logs {service}"),
              "Correct the first error in the messages.",
              ("Then start Chronicle again:", "chronicle up")))
define("doctor.service.stopped", "[code]{service}[/] is not running ({role})", state="alarm", form="line",
       steps=(("Show the messages of the service:", "chronicle logs {service}"),
              "Correct the first error in the messages.",
              ("Then start Chronicle again:", "chronicle up")))
define("doctor.service.missing", "[code]{service}[/] has not been created ({role})", state="alarm", form="line",
       steps=(("Start Chronicle. The command shows why the service could not be created:", "chronicle up"),
              "Correct the error that the command shows."))
define("doctor.service.unread", "Chronicle could not read the state of [code]{service}[/] ({role})",
       state="alarm", form="line",
       steps=("Check that the program that runs Chronicle's services answers: see the first item of this list.",
              DOCTOR_AGAIN))
define("doctor.db-backup.ok", "[code]db-backup[/] is running, and the last backup passed the restore test",
       state="ok", form="line")
define("doctor.db-backup.starting", "[code]db-backup[/] is making the first backup since the last start",
       state="action", form="line",
       steps=(("Nothing to fix. Run the check again later:", "chronicle doctor"),
              ("To follow the progress:", "chronicle logs db-backup")))
define("doctor.db-backup.missing", "[code]db-backup[/] has not been created, so no backups are being made",
       state="alarm", form="line",
       steps=(("Start Chronicle. The command shows why the service could not be created:", "chronicle up"),
              "Correct the error that the command shows."))
define("doctor.db-backup.stopped", "[code]db-backup[/] is not working, so no backups are being made",
       state="alarm", form="line",
       steps=(("Show the messages of the backup service:", "chronicle logs db-backup"),
              "Correct the first error in the messages.",
              ("Then start Chronicle again:", "chronicle up")))
define("doctor.keys.ok", "Both encryption keys and the key file permissions passed verification",
       state="ok", form="line")
define("doctor.keys.unsafe", translated(
    "Keep the data service running until the encryption checks pass",
    "Mantén el servicio de datos en funcionamiento hasta que se verifique el cifrado."),
    state="action", form="line", steps=(
        translated("Ask your IT contact to check the startup settings and who can read the encryption key file.",
                   "Pide al equipo de soporte que revise la configuración de inicio y quién puede leer el archivo de claves de cifrado."),
        translated("If the file exists, keep the file in place and check the matching backup separately.",
                   "Si el archivo existe, deja el archivo en su lugar y revisa la copia de seguridad correspondiente por separado."),
        (translated("Only if the file is missing, restore the key before restarting.",
                    "Solo si falta el archivo, restaura la clave antes de reiniciar."), "chronicle keys restore-from-backup"),
        (translated("Then run the check again.", "Después, repite la verificación."), "chronicle doctor"),
    ))
define("doctor.privileges.ok", "The study data keeps the access limits that protect the audit record",
       state="ok", form="line")
define("doctor.privileges.violation", "The study data no longer has the access limits that protect the audit record",
       state="action", form="line",
       steps=("Ask your IT contact to restore the study data from a backup that kept the access limits. The "
              "Details line names the problem.",))
define("doctor.privileges.unread", "Chronicle could not check the access limits of the study data",
       state="action", form="line",
       steps=("Make sure that [code]postgres[/] is running: see the item for [code]postgres[/] in this list.",
              DOCTOR_AGAIN))
define("doctor.privileges.broken", "Chronicle could not load the check of the access limits", state="action",
       form="line",
       steps=("Install this Chronicle release again from the release files, then run the check again.",))
define("doctor.reviewer.ok", "The Google Play reviewer study and test participant are active", state="ok",
       form="line")
define("doctor.reviewer.unavailable", "The Google Play reviewer study or test participant is not available",
       state="action", form="line",
       steps=("In the dashboard, create or activate the reviewer study and the test participant that "
              "[file]{env}[/] names.", DOCTOR_AGAIN))
define("doctor.reviewer.unset", "Google Play reviewer access is not set up", state="action", form="line",
       steps=("Before you send the app to Google Play for review, follow the section \"Google Play reviewer "
              "access\" in the Chronicle README.",))

# --------------------------------------------------------------------------------- storage space
define("doctor.space.ok", "{subject} has {percent}% free space ({gib} GiB)", state="ok", form="line")
define("doctor.space.low", "{subject} has only {percent}% free space ({gib} GiB)", state="action",
       form="line",
       steps=("Ask your IT contact for more storage space before Chronicle reaches the minimum free space.",),
       notes=("Below the minimum free space, [code]chronicle up[/] does not start Chronicle.",))
define("doctor.space.unread", "Chronicle could not read the free storage space of {subject_lower}", state="action",
       form="line",
       steps=("Ask your IT contact to check the free storage space of this computer.",))
define("doctor.reserve.ok", "There is enough free space to start Chronicle ({place})", state="ok", form="line")
define("doctor.reserve.short", "There is not enough free space to start Chronicle again ({place})",
       state="action", form="line",
       lead=("Chronicle is running now. If Chronicle stopped, Chronicle would not start again until more space is "
             "free.",),
       steps=("Ask your IT contact for more storage space for the place that the Details line names.",
              DOCTOR_AGAIN))
define("doctor.reserve.unread", "Chronicle could not measure the free space that Chronicle needs to start",
       state="action", form="line",
       steps=("Check that the program that runs Chronicle's services answers: see the first item of this list.",
              DOCTOR_AGAIN))
define("doctor.update-reserve.short", "There is not enough free space for the next update ({place})",
       state="action", form="line",
       steps=("Ask your IT contact for more storage space before the next update. The Details line names how much "
              "space the update needs.",),
       notes=("Without that space, [code]chronicle update[/] stops before changing anything.",))
define("doctor.space.check-failed", "Chronicle could not read the free storage space of this computer",
       state="action", form="line",
       steps=("Check that the program that runs Chronicle's services answers: see the first item of this list.",
              "Ask your IT contact to check the free storage space of this computer."))

# -------------------------------------------------------------------------------------- backups
define("doctor.backup-encryption.unconfirmed", "Chronicle cannot confirm that the backups are stored encrypted",
       state="action", form="line",
       steps=("Ask your IT contact to turn on encryption for the storage that holds [file]{backups}[/], or to record "
              "a reviewed exception in [code]BACKUP_STORAGE_ENCRYPTION_WAIVER[/] in [file]{env}[/].",))
define("doctor.data-encryption.unconfirmed", "Chronicle cannot confirm that the study data is stored encrypted",
       state="action", form="line",
       steps=("Ask your IT contact to put the storage of the program that runs Chronicle's services on encrypted "
              "storage, or to record a reviewed exception in [code]BACKUP_STORAGE_ENCRYPTION_WAIVER[/] in "
              "[file]{env}[/].",))
define("doctor.backup.ok", "The newest backup is recent and passed the restore test", state="ok", form="line")
define("doctor.backup.missing", "There is no recent backup that passed the restore test", state="alarm",
       form="line",
       steps=(("Show the messages of the backup service:", "chronicle logs db-backup"),
              "Correct the first error in the messages. The item about free space in this list can also be the "
              "cause.", DOCTOR_AGAIN))
define("doctor.backup-reserve.ok", "There is enough free space to test the next backup", state="ok", form="line")
define("doctor.backup-reserve.short", "There is not enough free space to test the next backup", state="action",
       form="line",
       steps=("Ask your IT contact for more storage space for the study data before the next backup. The Details "
              "line names how much space the test needs.",))
define("doctor.backup-footprint.ok", "The backup storage has room for the backups that the settings keep",
       state="ok", form="line")
define("doctor.backup-footprint.first", "No backup has been made yet", state="ok", form="line",
       notes=("The estimate of backup storage appears after the first backup.",))
define("doctor.backup-footprint.full", "The backup storage may not have room for every backup that the settings "
       "keep", state="action", form="line",
       steps=(("Choose a shorter time to keep backups, or ask your IT contact for more backup storage. To change "
               "the time:", "chronicle setup"),))
define("doctor.backup-footprint.unset", "No time to keep backups has been chosen", state="action", form="line",
       steps=(("Answer the questions about backups:", "chronicle setup"),))
define("doctor.backup-footprint.unread", "Chronicle could not measure the backup storage", state="action",
       form="line",
       steps=("Ask your IT contact to check that this account can open [file]{backups}[/].",))
define("doctor.change-log.ok", "The study data's change record has a normal size", state="ok", form="line")
define("doctor.change-log.large", "The study data's change record is larger than expected", state="action",
       form="line",
       steps=("[warn]Do not delete any file in Chronicle's folders.[/]",
              "Send the Details line to your IT contact. The record usually grows when a long task is still "
              "running."))
define("doctor.capacity.unread", "Chronicle could not measure the space that the study data and backups use",
       state="action", form="line",
       steps=("Make sure that [code]postgres[/] is running: see the item for [code]postgres[/] in this list.",
              DOCTOR_AGAIN))
define("doctor.secret-ages.ok", "Days since each password and key was made or changed: {ages}", state="ok",
       form="line",
       notes=("How often to change each one is your institution's decision.",))
define("doctor.secret-ages.unread", "Chronicle could not read when the passwords and keys were made or changed",
       state="action", form="line",
       steps=("Check that [code]CHRONICLE_SECRET_GENERATED_AT[/] is set in [file]{env}[/].",))

# ----------------------------------------------------------------------------------- monitoring
define("doctor.monitoring.ok", "The monitoring services are running", state="ok", form="line",
       lead=("Services: {services}.",))
define("doctor.monitoring.missing", "The monitoring service [code]{service}[/] has not been created",
       state="action", form="line",
       lead=("Chronicle keeps running without monitoring.",),
       steps=(("Start Chronicle. The command shows why the service could not be created:", "chronicle up"),
              "Correct the error that the command shows."))
define("doctor.monitoring.unhealthy", "The monitoring service [code]{service}[/] is not working ({state})",
       state="action", form="line",
       lead=("Chronicle keeps running without monitoring.",),
       steps=(("Show the messages of the service:", "chronicle logs {service}"),
              "Correct the first error in the messages.",
              ("Then start the service again:", "chronicle compose up -d {service}")))
define("doctor.monitoring.unread", "Chronicle could not read the state of the monitoring services",
       state="action", form="line",
       steps=(("Show the monitoring services:", "chronicle monitoring status"),))
define("doctor.monitoring.off", "Monitoring is turned off", state="action", form="line",
       steps=(("To turn on monitoring, answer yes to the monitoring question:", "chronicle setup"),))
define("doctor.metrics.ok", "The measurements of the services are being collected", state="ok", form="line")
define("doctor.metrics.fail", "Some measurements of the services are missing or out of date", state="action",
       form="line",
       steps=(("Show the monitoring services:", "chronicle monitoring status"),
              "Fix the service that is not running, then run the check again."))
define("doctor.logs.ok", "The service messages reach the monitoring record", state="ok", form="line")
define("doctor.logs.fail", "A test message did not reach the monitoring record", state="action", form="line",
       steps=(("Show the messages of the message collector:", "chronicle logs fluent-bit"),
              "Correct the first error in the messages, then run the check again."))
define("doctor.monitoring-check.fail", "Chronicle could not test the monitoring services", state="action",
       form="line",
       steps=(("Show the monitoring services:", "chronicle monitoring status"),))
define("doctor.alerts.none", "No alert is active", state="ok", form="line")
define("doctor.alerts.firing", "Monitoring has {count} active alert(s): {names}", state="action", form="line",
       steps=(("Read the section of each alert in the monitoring guide. Each section names the fix:",
               "less {runbook}"),))
define("doctor.alerts.unread", "Chronicle could not read the alerts from monitoring", state="action", form="line",
       steps=(("Show the monitoring services:", "chronicle monitoring status"),))
define("doctor.alert-route.webhook", "Alerts go to the alert address in the settings", state="ok", form="line")
define("doctor.alert-route.webhook-and-log", "Alerts go to the alert address in the settings and to this "
       "computer's system record", state="ok", form="line")
define("doctor.alert-route.log", "Active alerts go to this computer's system record every 15 minutes",
       state="ok", form="line",
       notes=("No alert address is set, so alerts reach a person only if someone reads the system record.",))
define("doctor.alert-route.nowhere", "Alerts reach no one", state="action", form="line",
       lead=("No alert address is set, and {gap}.",),
       steps=("Ask your IT contact to install and turn on the cron service, then set "
              "[code]CHRONICLE_RECONCILE_ENABLED=true[/] in [file]{env}[/]. Or add the alert address "
              "[code]CHRONICLE_ALERT_WEBHOOK_URL[/] to [file]{env}[/].",
              ("Then start Chronicle again:", "chronicle up")))

# ------------------------------------------------------------------------------- a row with no message
define("doctor.other.ok", "{check}", state="ok", form="line")
define("doctor.other.warn", "{check} needs a change", state="action", form="line",
       steps=("The Details line names the problem and the fix.",))
define("doctor.other.fail", "{check} does not work", state="alarm", form="line",
       steps=("The Details line names the problem and the fix.",))

# ------------------------------------------------------------------------------------ chronicle status
define(
    "status.summary.ok", "Chronicle services", state="ok",
    lead=("The listed services are running or have finished successfully.",),
    steps_title="For a full check",
    steps=(("Run the full check of this computer:", "chronicle doctor"),),
)
define(
    "status.summary.action", "Chronicle services: some services are not working", state="action",
    lead=("To find what to fix, you need the full check of this computer.",),
    steps=(("Run the full check:", "chronicle doctor"), "Fix the first item that the check marks with ✖."),
    why=(("What this list shows", "This list shows only whether each service runs. The full check also shows why a "
          "service does not work and what to do."),),
)
define(
    "status.summary.none", "Chronicle services: no service is running", state="action",
    lead=("To start the study's services, you need to start Chronicle.",),
    steps=(("Start Chronicle:", "chronicle up"),),
    why=(("What this list shows", "No service of this Chronicle installation is running on this computer."),),
)
define("status.service.ok", "[code]{service}[/] is running{health}", state="ok", form="line")
define("status.service.completed", "[code]{service}[/] finished successfully", state="ok", form="line")
define("status.service.problem", "[code]{service}[/] is {state}{health}", state="alarm", form="line")
define("status.unread", "Chronicle could not read the state of the services", state="action",
       lead=("To see the state of the services, you need the program that runs Chronicle's services to answer.",),
       steps=(("Run the full check:", "chronicle doctor"),
              "Fix the first item that the check marks with ✖."),
       why=(("Why the list is missing", "The program that runs Chronicle's services did not answer. The Details line "
             "names the error."),))

# ---------------------------------------------------------------------------------- services.py
define("services.monitoring.compose-error", "Monitoring could not be started", state="action", form="line",
       lead=("Chronicle itself is running.",),
       steps=("Correct the error in the Details line.", ("Then start Chronicle again:", "chronicle up")))
define("services.monitoring.problem", "Monitoring may not have started", state="action", form="line",
       lead=("Chronicle itself is running.",),
       steps=(("Check the monitoring services:", "chronicle doctor"),))
define("services.monitoring.unread", "Chronicle could not read the state of the monitoring services",
       state="action", form="line",
       lead=("Chronicle itself is running. Services: {services}.",),
       steps=(("Check the monitoring services:", "chronicle doctor"),))
define("services.monitoring.failed", "The monitoring service [code]{service}[/] is not working ({state})",
       state="action", form="line",
       lead=("Chronicle itself is running.",),
       steps=(("Show the messages of the service:", "chronicle logs {service}"),))
define("services.monitoring.not-created", "Some monitoring services were not created: {services}",
       state="action", form="line",
       lead=("Chronicle itself is running. A service that was not created has no messages to read.",),
       steps=("Correct the error that the program that runs Chronicle's services showed above.",
              ("Then start Chronicle again. The command shows the error again if the services still cannot be "
               "created:", "chronicle up")))
define("services.monitoring.no-container", "Some monitoring services have not been created: {services}",
       state="action", form="line",
       lead=("Chronicle itself is running. A service that was not created has no messages to read.",),
       steps=(("Start Chronicle again. The command shows why the services cannot be created:", "chronicle up"),))
define("services.monitoring.degraded", "Monitoring is not fully working", state="action", form="line",
       lead=("Until monitoring works, some dashboards, measurements, messages or alerts may be missing.",),
       steps=(("Check the monitoring services:", "chronicle doctor"),))
define("services.unawaited.unread", "Chronicle could not read the state of {services}", state="action",
       form="line",
       steps=(("Check the services:", "chronicle doctor"),))
define("services.unawaited.first-backup", "[code]db-backup[/] is making the first backup since this start",
       form="line",
       lead=("The safety copy made before the update is kept until then.",),
       steps=(("To see when the backup has finished:", "chronicle doctor"),))
define("services.unawaited.starting", "[code]{service}[/] is still starting", form="line",
       steps=(("To see the state of the service:", "chronicle doctor"),))
define("services.unawaited.not-created", "[code]{service}[/] has not been created", state="action", form="line",
       lead=("Chronicle itself is running. A service that was not created has no messages to read.",),
       steps=(("Start Chronicle. The command shows why the service could not be created:", "chronicle up"),
              "Correct the error that the command shows."))
define("services.unawaited.failed", "[code]{service}[/] is not working ({state})", state="action", form="line",
       lead=("Chronicle itself is running.",),
       steps=(("Show the messages of the service:", "chronicle logs {service}"),
              "Correct the first error in the messages.",
              ("Then start Chronicle again:", "chronicle up")))
define("services.unawaited.timeout", "{services} may not have started", state="action", form="line",
       lead=("Chronicle itself is running. The start did not finish within {seconds} seconds and was stopped.",),
       steps=(("Check the services:", "chronicle doctor"),))
define("services.unawaited.failed-start", "{services} could not be started", state="action", form="line",
       lead=("Chronicle itself is running.",),
       steps=(("Check the services:", "chronicle doctor"),))
