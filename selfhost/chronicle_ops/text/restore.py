"""Messages of chronicle restore and chronicle rollback (chronicle_ops/restore.py, chronicle_ops/dump.py,
chronicle_ops/receipts.py). The restore container's own lines are in selfhost/restore.sh."""
from . import define, COPY, SEND_IT  # noqa: F401

DOCTOR = ("Run this command. The command lists anything that needs fixing on this computer:", "chronicle doctor")
GUIDE = ("Open the restore guide and follow the part named [b]Interrupted restore recovery[/]: "
         "[file]{guide}[/]")
NOT_STARTED_WHY = (("Why Chronicle stopped first", "Chronicle checks everything that can be checked before the "
                    "restore stops anything, so a problem found here leaves the study running as before."),)

# ------------------------------------------------------------------------------- progress
define("restore.heading", "Restore from the backup file {file}", form="heading")
define("restore.checking", "Checking that the backup file is complete. Chronicle stops nothing until this check "
       "passes.", form="line")
define("restore.rechecking", "Checking the backup file again, now that you have confirmed the restore.", form="line")
define("restore.stopping", "Stopping the parts of Chronicle that write study data: {services}", form="line")
define("restore.starting", "Starting Chronicle. Chronicle waits up to {seconds} seconds for the main parts to be "
       "ready.", form="line")

# ------------------------------------------------------------------------------- results
define("restore.confirm-replacement", "If you answer yes, Chronicle will register data store {target} as the new "
       "destination for project {project}.", form="line")
define("restore.supersede", "Replace the rejected backup approval {old} with {new}.", form="line")
define("restore.preflight-released", "The restore checks did not finish. Chronicle left the services unchanged.",
       form="line")
define("restore.new-not-restored", "The backup was not restored to the new data store.", state="action", form="line",
       lead=("Keep Chronicle stopped and retry the restore with the backup you reviewed.",))
define("restore.complete", "The restore is complete", state="ok",
       lead=("Chronicle is running again with the data from the backup file. The restore took {seconds} seconds.",),
       steps=(("Check that Chronicle answers as expected:", "chronicle verify"),))
define("restore.complete-stopped", "The restore is complete. Chronicle stays stopped", state="ok",
       lead=("The study's data on this computer now comes from the backup file. The restore took {seconds} seconds. "
             "Chronicle stays stopped, because you used [code]--no-start[/].",),
       steps=(("Start Chronicle when you are ready:", "chronicle up"),
              ("Then check that Chronicle answers as expected:", "chronicle verify")))
define("restore.recovered-unchanged", "The interrupted restore is closed", state="ok",
       lead=("The interrupted restore stopped before the restore changed anything, so the study's data is the "
             "same as before the restore began. Chronicle removed the record of the interrupted restore.",))
define("restore.recovered-unchanged-stopped", "The interrupted restore is closed. Chronicle stays stopped", state="ok",
       lead=("The study's data is the same as before the restore began. Chronicle removed the record of the "
             "interrupted restore.",),
       steps=(("Start Chronicle when you are ready:", "chronicle up"),))

# ------------------------------------------------------------------------------- questions
_ANSWER = (("y", "Yes, go on."), ("N", "No, stop here. Any other answer, Enter included, also stops here."))
_REPLACE_DATA = ("If you answer yes, Chronicle would do these things, in this order:",
                 "1) Stop the parts of Chronicle that write data. Phones cannot upload while those parts are stopped.",
                 "2) Save the study's current data to a safety copy in [file]{backups}[/]. The name of the safety "
                 "copy starts with pre-restore-.",
                 "3) Replace the study's data on this computer with the data in [file]{file}[/]. Data recorded on "
                 "this computer after the backup file was made would then be only in the safety copy. Withdrawals "
                 "recorded after that time, and requests to remove a participant's data, stay in force.")
define("restore.confirm", "Replace the study's data with the backup file?", form="question",
       lead=_REPLACE_DATA + ("4) Start Chronicle again.",),
       keys=_ANSWER)
define("restore.confirm-no-start", "Replace the study's data with the backup file?", form="question",
       lead=_REPLACE_DATA + ("4) Leave Chronicle stopped, because you used [code]--no-start[/].",),
       keys=_ANSWER)
define("restore.confirm-rollback", "Go back to the previous version with this backup file?", form="question",
       lead=("If you answer yes, Chronicle would stop, replace the study's data with the data in [file]{file}[/], "
             "and start the previous version. The screen above shows what the replacement changes.",),
       keys=_ANSWER)
define("restore.confirm-resume-restored", "Finish the interrupted restore?", form="question",
       lead=("The interrupted restore had already put the backup data in place. If you answer yes, Chronicle would "
             "start with that data. Chronicle would not apply the backup file a second time.",),
       keys=_ANSWER)
define("restore.confirm-resume-restored-no-start", "Finish the interrupted restore?", form="question",
       lead=("The interrupted restore had already put the backup data in place. If you answer yes, Chronicle would "
             "check that data and stay stopped. Chronicle would not apply the backup file a second time.",),
       keys=_ANSWER)
define("restore.confirm-release-unchanged", "Close the interrupted restore?", form="question",
       lead=("The interrupted restore stopped before the restore changed the study's data. If you answer yes, "
             "Chronicle would restart the stopped parts before removing the record of the interrupted restore.",),
       keys=_ANSWER)
define("restore.confirm-release-unchanged-no-start", "Close the interrupted restore?", form="question",
       lead=("The interrupted restore stopped before the restore changed the study's data. If you answer yes, "
             "Chronicle would remove the record of the interrupted restore and stay stopped.",),
       keys=_ANSWER)
define("restore.cancelled", "The restore was cancelled. Chronicle changed nothing.", form="line")
define("restore.needs-terminal", "The restore needs your answer, and this window cannot ask for one",
       state="action",
       lead=("To restore, you need to run the command in a terminal window where you can type, or to add "
             "[code]--yes[/] after reading the restore guide.",),
       steps=("Run the same command again in a terminal window.",
              "Or read the restore guide [file]{guide}[/], then add [code]--yes[/] to the command."),
       why=(("Why Chronicle asks", "A restore replaces the study's data on this computer, so Chronicle asks before "
             "the restore begins. [code]--yes[/] gives that answer in advance."),))

# --------------------------------------------------------------- refusals before anything stops
define("restore.state-missing", "The Chronicle state folder does not exist", state="action",
       lead=("To restore, you need the state folder that the settings file names: [file]{state}[/]",),
       steps=("Check the value of [code]CHRONICLE_STATE_DIR[/] in the settings file of this installation.",
              DOCTOR),
       why=NOT_STARTED_WHY)
define("restore.dump-unusable", "Chronicle cannot use the backup file {file}", state="action",
       lead=("To restore, you need a backup file inside the backups folder [file]{backups}[/]. The name of the file "
             "ends in .sql.gz.",),
       steps=("Find the backup file you want in [file]{backups}[/]. The daily backups are in the folder named daily.",
              ("Name the file as /backups/ followed by the place of the file inside the backups folder, "
               "for example:", "chronicle restore --trusted-sha256=YOUR_CODE /backups/daily/chronicle-20261209.sql.gz")),
       why=(("Why only that folder", "Chronicle restores only files inside the backups folder, so a typing mistake "
             "cannot point the restore at another file."),) + NOT_STARTED_WHY)
define("restore.dump-empty", "The backup file {file} is empty", state="action",
       lead=("To restore, you need a backup file that holds the study's data.",),
       steps=("Choose another backup file from [file]{backups}[/].",
              ("Run the restore again with that file:", "chronicle restore --trusted-sha256=YOUR_CODE /backups/daily/FILE_NAME")),
       why=NOT_STARTED_WHY)
define("restore.digest-mismatch", "The backup file does not match the SHA-256 code you gave", state="action",
       lead=("To restore, you need the SHA-256 code that was recorded for this exact backup file, in the study's "
             "own records.",),
       steps=("Check that the file name is the backup file you meant to restore.",
              "Check the SHA-256 code against the study's record of the code, character by character.",
              "Run the restore again with the matching file and code."),
       why=(("Why the code matters", "The code proves that the file is the same file the study recorded. A file "
             "that was changed since then would have a different code."),) + NOT_STARTED_WHY)
define("restore.dump-incomplete", "The backup file failed the completeness check", state="action",
       lead=("To restore, you need a complete backup file that Chronicle can read. Chronicle could not read "
             "[file]{file}[/] as a complete backup.",),
       steps=("Choose another backup file from [file]{backups}[/], for example the backup of the day before.",
              "Run the restore again with that file and the SHA-256 code recorded for that file."),
       why=NOT_STARTED_WHY)
define("restore.dump-not-chronicle", "The backup file is in a form Chronicle cannot restore", state="action",
       lead=("To restore, you need a backup file that Chronicle's own backup wrote. The file [file]{file}[/] did "
             "not pass the checks for that form.",),
       steps=("Choose a backup file from [file]{backups}[/].",
              "Run the restore again with that file and the SHA-256 code recorded for that file."),
       why=(("Why Chronicle refuses other files", "A file in another form could contain instructions that run "
             "during a restore. Chronicle restores only the form that Chronicle's backup writes."),) + NOT_STARTED_WHY)
define("restore.dump-newer", "The backup file comes from a newer version of Chronicle", state="action",
       lead=("To restore this file, you need Chronicle {version} or a newer version on this computer.",),
       steps=(("Update Chronicle first:", "chronicle update"),
              "Then run the restore again."),
       why=(("Why the version matters", "A newer version can store data in a form that this version cannot read."),)
       + NOT_STARTED_WHY)
define("restore.dump-too-old", "The backup file comes from a version of Chronicle that this version cannot restore",
       state="action",
       lead=("To restore, you need a backup file made by Chronicle {version} or by an earlier version that the "
             "upgrade guide lists as supported.",),
       steps=("Choose a newer backup file from [file]{backups}[/].",
              "If no newer backup file exists, read the part of the upgrade guide about a fresh installation."),
       why=NOT_STARTED_WHY)
define("restore.unresolved-marker", "An earlier restore did not finish", state="alarm",
       lead=("Before a new restore, you need to settle the earlier restore. Chronicle found the record that the "
             "earlier restore leaves until the earlier restore is settled.",),
       steps=("Do not start Chronicle.", GUIDE),
       why=(("Why Chronicle stopped", "If a new restore ran now, Chronicle could not tell which restore changed the "
             "study's data."),))
define("restore.blocked-update", "Chronicle cannot restore while an update is unfinished", state="action",
       lead=("To restore, you need to finish or undo the update first.",),
       steps=(DOCTOR, "Run the command that the check names for the update. Then run the restore again."),
       why=(("Why one change at a time", "An update and a restore both change the study's data. If both ran "
             "together, the result could not be checked."),))
define("restore.blocked-rotation", "Chronicle cannot restore while a secret change is unfinished", state="action",
       lead=("To restore, you need to finish or undo the secret change first.",),
       steps=(DOCTOR, "Run the command that the check names for the secret change. Then run the restore again."),
       why=(("Why one change at a time", "A secret change and a restore both restart Chronicle. If both ran together, "
             "the result could not be checked."),))
define("restore.raced-update", "An update started while the restore was getting ready, so the restore did not "
       "start", state="action",
       lead=("To restore, you need to wait until the update has finished.",),
       steps=(DOCTOR, "When the check shows no unfinished update, run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.raced-rotation", "A secret change started while the restore was getting ready, so the restore did "
       "not start", state="action",
       lead=("To restore, you need to wait until the secret change has finished.",),
       steps=(DOCTOR, "When the check shows no unfinished secret change, run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.blocked-restore", "Another restore is running or did not finish", state="action",
       lead=("Before a new restore, you need to finish the other restore.",),
       steps=(DOCTOR, ("If the check shows an interrupted restore, finish the interrupted restore:",
                       "chronicle restore --recover")),
       why=(("Why one restore at a time", "Two restores together would both replace the study's data, and the "
             "result could not be checked."),))
define("restore.already-running", "A restore is already running on this computer", state="action",
       lead=("Before a new restore, you need to wait until the running restore has finished.",),
       steps=(("Check what is running:", "chronicle status"), DOCTOR),
       why=(("Why one restore at a time", "Two restores together would both replace the study's data, and the "
             "result could not be checked."),))
define("restore.lock-create-failed", "Chronicle could not write the record that keeps other commands out during "
       "the restore", state="action",
       lead=("To restore, you need free space and write access in the state folder [file]{state}[/].",),
       steps=("Check the free space of this computer, and that your account can write to the state folder.",
              "Run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.no-space-for-copy", "There is not enough free space for a working copy of the backup file",
       state="action",
       lead=("To restore, you need {needed} free in [file]{backups}[/]. The restore works from a private copy of the "
             "backup file, so the backup file cannot change during the restore.",),
       steps=("Free space in the backups folder, for example by moving old backup files to the study's storage.",
              "Run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.services-unreadable", "Chronicle could not read which of Chronicle's parts are running",
       state="action",
       lead=("To restore, you need Chronicle's own service list to answer. The Details line names what failed.",),
       steps=(("Check what is running:", "chronicle status"), DOCTOR),
       why=NOT_STARTED_WHY)
define("restore.service-missing", "The settings of this installation have no part named {service}",
       state="action",
       lead=("To restore, you need the settings that this version of Chronicle installed.",),
       steps=(("Check the settings:", "chronicle check"), DOCTOR),
       why=NOT_STARTED_WHY)

# ------------------------------------------------------------------- stopping and restoring
define("restore.stop-failed", "Chronicle could not stop every part that writes data, so the restore did not start",
       state="action", calm=True,
       lead=("To restore, you need every part that writes data to stop first.",),
       steps=(DOCTOR, "Fix what the check names. Then run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.still-running", "The part {service} was still running, so the restore did not start",
       state="action", calm=True,
       lead=("To restore, you need every part that writes data to stop first.",),
       steps=(DOCTOR, "Fix what the check names. Then run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.rolled-back", "The backup could not be applied, so Chronicle kept the study's data as before",
       state="action", calm=True,
       lead=("To go on, you need a newer backup file, or you can keep using the study's current data. The study's "
             "data is the same as before the restore began.",),
       steps=("Choose a newer backup file from [file]{backups}[/] and run the restore again.",
              ("Or keep the current data, and check that Chronicle is running:", "chronicle status")),
       why=(("What happened", "The restore runs as one change. Chronicle undid the whole change when one part of the "
             "change failed."),))
define("restore.failed-before-change", "The restore stopped before the restore changed anything", state="action",
       calm=True,
       lead=("To restore, you need to fix the problem that the lines above name.",),
       steps=(DOCTOR, "Then run the restore again."),
       why=NOT_STARTED_WHY)
define("restore.failed-stopped", "The restore failed, and Chronicle was left stopped on purpose", state="alarm",
       form="line",
       lead=("The screen below has what to do.",))
define("restore.preserved", "Do not start Chronicle until the interrupted restore is settled", state="alarm",
       lead=("Before Chronicle starts again, you need to settle the interrupted restore. Chronicle kept the record of "
             "the interrupted restore in [file]{lock}[/].",),
       steps=(("Check that no restore is still running:", "chronicle status"),
              GUIDE,
              "If the guide does not settle the restore, copy this screen. " + COPY,
              SEND_IT),
       why=(("Why Chronicle stays stopped", "If Chronicle started before the restore is settled, phones could upload "
             "into data that the restore had only partly replaced."),))
define("restore.restarting-previous", "The study's data was not replaced. Chronicle is starting the parts that were "
       "running before: {services}", form="line")
define("restore.previous-restarted", "The parts that were running before the restore are running again.",
       state="ok", form="line")
define("restore.previous-not-restarted", "The study's data was not changed. Chronicle could not confirm that every "
       "part started again.", state="action", form="line",
       lead=("Chronicle kept the restore record. Follow the recovery instructions below.",))
define("restore.restart-failed-stopping", "Chronicle could not restart the previous services safely. Chronicle is "
       "stopping the parts that write data again.", state="action", form="line")
define("restore.lock-release-failed", "Chronicle could not remove the record of the restore", state="action",
       lead=("To run Chronicle commands again, you need to remove the record [file]{lock}[/] by following the "
             "restore guide.",),
       steps=(GUIDE,),
       why=(("Why the record matters", "While the record exists, Chronicle refuses other commands that change the "
             "study's data."),))
define("restore.lock-not-released", "The restore finished, but Chronicle could not remove the record of the restore",
       state="alarm", form="line",
       lead=("The screen below has what to do.",))

# --------------------------------------------------------------------------- starting
define("restore.start-failed-stopping", "Chronicle did not become ready after the restore. Chronicle is stopping the "
       "parts that write data again.", state="action", form="line")
define("restore.ca-export-failed-stopping", "Chronicle could not export the trial certificate authority after the "
       "restore. Chronicle is stopping the parts that write data again.", state="action", form="line")
define("restore.stop-unconfirmed", "Chronicle could not confirm that every part stopped.", state="action",
       form="line")
define("restore.restored-unhealthy", "The study's data is restored, but Chronicle did not become ready",
       state="alarm", form="line",
       lead=("The screen below has what to do.",))
define("restore.restored-no-ca", "The study's data is restored, but Chronicle could not export the trial "
       "certificate authority", state="alarm", form="line",
       lead=("The screen below has what to do.",))

# --------------------------------------------------------------------------- --recover
define("restore.recover-no-lock", "There is no interrupted restore to finish", state="action",
       lead=("To use [code]--recover[/], you need an interrupted restore. Chronicle found no record of one, or the "
             "record is not safe to read.",),
       steps=(DOCTOR,),
       why=(("Why Chronicle stopped", "Chronicle finishes a restore only from Chronicle's own record of the "
             "restore."),))
define("restore.recover-record-unsafe", "The record of the interrupted restore is incomplete", state="alarm",
       lead=("To finish the restore, you need a complete record. Keep the record unchanged.",),
       steps=("Do not start Chronicle.", GUIDE),
       why=(("Why Chronicle stopped", "Without a complete record, Chronicle cannot tell how far the interrupted "
             "restore went."),))
define("restore.recover-uncertain", "Chronicle cannot tell whether the interrupted restore changed the study's data",
       state="alarm",
       lead=("To settle the restore, you need to follow the restore guide. Keep every file of the interrupted "
             "restore as the file is.",),
       steps=("Do not start Chronicle.", GUIDE,
              "If the guide does not settle the restore, copy this screen. " + COPY, SEND_IT),
       why=(("Why Chronicle stopped", "The restore was stopped while the restore was replacing the data. Only the "
             "steps in the guide can show which data is in place."),))
define("restore.data-store-unreachable", "Chronicle's data store is not running", state="action",
       lead=("To finish the restore, you need Chronicle's data store to run.",),
       steps=(("Check what is running:", "chronicle status"), DOCTOR),
       why=(("Why Chronicle stopped", "Chronicle checks the restored data before Chronicle starts with the data."),))
define("restore.released-not-started", "The interrupted restore is still open", state="action",
       lead=("To bring Chronicle back, you need to follow the recovery instructions in the restore guide.",),
       steps=("Do not start Chronicle.", GUIDE),
       why=(("Why Chronicle kept the restore record", "Chronicle could not confirm that every part started again."),))
define("restore.service-list-failed", "Chronicle could not read the list of Chronicle's parts", state="action",
       lead=("To go on, you need Chronicle's own service list to answer. The Details line names what failed.",),
       steps=(DOCTOR,),
       why=(("Why Chronicle stopped", "Chronicle starts and stops only the parts on that list."),))

# --------------------------------------------------------------------------- backup retention
define("restore.retention-new-record", "Chronicle has no record of the backup clock yet. Old backups are kept for "
       "the full keeping time, counted from now.", form="line")
define("restore.retention-clock-jump", "The computer's clock jumped. Chronicle keeps every existing backup and counts "
       "the keeping time from now.", state="action", form="line",
       steps=("Check that the computer's clock shows the correct time in UTC.",))
define("restore.retention-record-not-written", "Chronicle could not write the record of the backup clock. Old backups "
       "are removed by the clock that Chronicle already checked.", state="action", form="line")
define("restore.retention-paused", "Chronicle keeps every backup for now, because Chronicle cannot check the "
       "computer's clock.", state="action", form="line",
       steps=(DOCTOR,))

# --------------------------------------------------------------------------- receipts
define("receipt.event-not-recorded", "The command finished, but the monitoring could not record the command.",
       state="action", form="line")
define("receipt.not-written-completed", "The command finished, but Chronicle could not write the record of the "
       "command.", state="action", form="line",
       steps=("Check the free space of this computer.",))
define("receipt.not-written-failed", "The command failed, and Chronicle could not write the record of the "
       "command.", state="action", form="line",
       steps=("Check the free space of this computer.",))

# --------------------------------------------------------------------------- rollback
define("rollback.replaces", "Going back replaces the study's data with an earlier backup", form="screen",
       lead=("The backup file [file]{file}[/] shows a last modified time of {written}, {age}.",
             "If you go on, Chronicle would replace the data recorded on this computer since the backup was made, "
             "including uploads and new enrollments. Withdrawals and requests to remove a participant's data stay in force.",
             "Before the restore, Chronicle saves a safety copy of the data being replaced. The safety copy is "
             "in [file]{backups}[/], and the name starts with pre-restore-."))
define("rollback.dump-undated", "Chronicle could not read the date of the backup file. The restore checks the file "
       "again before the restore changes anything.", state="action", form="line")
define("rollback.not-started", "The rollback did not start, and Chronicle changed nothing.", state="action",
       form="line")
define("rollback.restore-into-previous", "The previous version keeps the study's data in a store of the previous "
       "version's own. Chronicle restores the backup file into that store before the previous version starts.",
       form="line")
define("rollback.no-restore-needed", "The previous version still has the study's data in a store of the previous "
       "version's own, so no restore is needed.", form="line")
define("rollback.facts-kept", "Some records made after the update were kept aside, because {version} cannot "
       "store the records", state="action", form="line",
       lead=("The records are saved in [file]{file}[/] and are not part of the restored data.",),
       steps=("Keep the file. Chronicle does not apply the records again by itself: each record needs a decision "
              "by the study team.",
              "The upgrade guide explains each kind of record, in the part named [b]Facts the previous release "
              "cannot hold[/]: [file]{guide}[/]"))
define("rollback.volumes-left", "Chronicle could not verify or remove the storage named on the Details line.",
       state="action", form="line",
       steps=("Ask your IT contact to check which version uses that storage before retrying the update.",))
define("rollback.settings-unreadable", "Chronicle could not read the settings of the previous version.",
       state="action", form="line",
       steps=(("Check the state of every part:", "chronicle doctor"),))
define("rollback.restore-failed", "Going back to the previous version stopped during the restore", state="alarm",
       lead=("To finish going back, you need to keep every file of the unfinished rollback as the file is.",),
       steps=("Do not start Chronicle.", DOCTOR,
              "Run the command that the check names. That command continues the rollback from the last part that "
              "Chronicle recorded."),
       why=(("Why Chronicle stays stopped", "Chronicle records each part of a rollback. If Chronicle started now, "
             "phones could upload into data that the rollback had only partly replaced."),))
define("rollback.from-is-current", "The folder after --from is the version that runs now", state="action",
       lead=("To go back, you need the folder of the previous version after [code]--from[/].",),
       steps=("Find the previous version's folder. The folder name starts with chronicle-selfhost- and ends in "
              "/selfhost.",
              ("Run the rollback again with that folder:", "chronicle rollback --from PREVIOUS_FOLDER "
               "--trusted-sha256=YOUR_CODE BACKUP_FILE")),
       why=(("Why Chronicle stopped", "A rollback goes from the version that runs now to an earlier version, so the "
             "two folders must differ."),))
define("rollback.from-not-release", "The folder after --from is not a Chronicle version that can take over",
       state="action",
       lead=("To go back, you need the [file]selfhost[/] folder of a previous Chronicle version that has this "
             "installation's settings file.",),
       steps=("Check the folder you typed after [code]--from[/]: {previous}",
              ("Run the rollback again with the right folder:", "chronicle rollback --from PREVIOUS_FOLDER "
               "--trusted-sha256=YOUR_CODE BACKUP_FILE")),
       why=(("Why Chronicle stopped", "Chronicle starts the previous version from that folder, with that folder's "
             "settings."),))
define("rollback.settings-unsafe", "The settings file {file} is not protected", state="action",
       lead=("To go back, you need a settings file that only your account can read.",),
       steps=("Make the file readable by your account only. The Details line has the command that does this.",
              "Run the rollback again."),
       why=(("Why Chronicle checks", "The settings file holds the passwords of this installation."),))
define("rollback.other-deployment", "The two versions belong to different installations", state="action",
       lead=("To go back, you need the previous version of this same installation.",),
       steps=("Check the folder you typed after [code]--from[/].", DOCTOR),
       why=(("Why Chronicle stopped", "Going back to another installation's version would start that installation "
             "with this installation's data."),))
define("rollback.other-journal", "An unfinished rollback or update between other versions is on record",
       state="action",
       lead=("To go on, you need to finish the change that is on record first.",),
       steps=(DOCTOR, "Run the command that the check names."),
       why=(("Why Chronicle stopped", "Chronicle finishes one recorded change before Chronicle starts another."),))
