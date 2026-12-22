"""Messages of chronicle update, rollback's release side and cleanup (chronicle_ops/update.py, upgrade.py, release.py, migrations.py, images.py, image_signatures.py, slh_signature.py)."""
from . import define, COPY, SEND_IT  # noqa: F401

DOCTOR = ("Run this command. The command checks this computer and lists anything to fix:", "chronicle doctor")
UPDATE = ("Run the update again:", "chronicle update")
CONTACT = ("If the same problem comes up again, copy this screen, including the Details line. " + COPY)
DETAILS_WHY = ("What the Details line is", "The Details line describes the problem in technical terms. Your IT "
               "contact can use the Details line to find the cause.")
NOTHING_CHANGED_WHY = ("What Chronicle did", "Chronicle checks a new version before Chronicle installs the new "
                       "version. This check stopped the update, so the installed version still runs as before.")

# ------------------------------------------------------------------------------- update --check
define(
    "update.check-available", "Version {version} is available", state="action",
    lead=("This server runs version {current}. To install version {version}, you need to run the command below "
          "when the study can pause for the update.",),
    steps=(("Install the new version:", "chronicle update"),),
    why=(("What the command does", "The command shows what changed, makes a safety copy of the study's data, "
          "installs version {version} and checks the new version."),
         ("If the new version failed a check", "Chronicle would put version {current} back by itself, with the "
          "study's data as the data was before the update.")),
)
define(
    "update.check-current", "Chronicle is up to date", state="ok",
    lead=("This server runs version {current}. The newest published version is {version}.",),
)
define(
    "update.versions", "Installed version: {current}. Version to install: {version}.", form="text",
)
define(
    "update.newer-than-published", "Nothing to update", state="ok",
    lead=("This server runs version {current}, which is newer than the newest published version, {version}.",),
)

# ------------------------------------------------------------------------------------ discovery
define(
    "update.download-retry", "A download from {host} did not finish. Chronicle waits a little and tries again.",
    form="line",
)
define(
    "update.source-retry", "The place that lists new versions did not answer. Chronicle asks the next place.",
    form="line",
)
define(
    "update.release-skipped", "Version {version} is listed, but the version is not complete. Chronicle leaves "
    "version {version} out.", form="line",
)
define(
    "update.tag-skipped", "Version {version} is named in the list of versions, but nothing is published under "
    "that name. Chronicle leaves version {version} out.", form="line",
)
define(
    "update.no-source", "Chronicle could not reach the place where new versions are published", state="action",
    lead=("To look for a new version, you need this server to reach the internet, directly or through the "
          "proxy server of your institution.",),
    steps=(("Find out which address this server cannot reach:", "chronicle update --check"),
           "Ask your IT contact to allow this server to reach the address that the check names.",
           UPDATE),
    why=(NOTHING_CHANGED_WHY, DETAILS_WHY),
)
define(
    "update.none-published", "No finished version of Chronicle is published yet", state="action",
    lead=("To update, you need a published version. The list of versions has no finished version.",),
    steps=(("Look again later:", "chronicle update --check"),),
    why=(NOTHING_CHANGED_WHY,),
)
define(
    "update.version-not-found", "Version {version} is not among the published versions", state="action",
    lead=("To install a chosen version, you need the exact number of a published version.",),
    steps=(("See which version is the newest:", "chronicle update --check"),
           ("Install the newest version:", "chronicle update"),),
    why=(NOTHING_CHANGED_WHY,),
)

# ------------------------------------------------------------------------------------ refusals
define(
    "update.failed", "The update stopped before the new version was installed", state="action", calm=True,
    lead=("The installed version still runs as before. To update, you need to fix the problem in the Details "
          "line first.",),
    steps=(DOCTOR, "Fix each item that the check marks with ✖ or ▲.", UPDATE, CONTACT, SEND_IT),
    why=(NOTHING_CHANGED_WHY, DETAILS_WHY),
)
define(
    "update.signature-refused", "The new version does not carry a valid signature", state="action", calm=True,
    lead=("Chronicle installed nothing. To update, you need a copy of the new version whose signature matches "
          "the key of this installation.",),
    steps=(("Run the update again later. A download that was cut short gives this result too:", "chronicle update"),
           CONTACT,
           "Send the copied lines to your IT contact and to your study's Chronicle contact. Until then, do not "
           "install Chronicle from another source."),
    why=(("Why Chronicle checks the signature", "The signature shows that the new version comes from the "
          "Chronicle team and that nobody changed the new version on the way."),
         ("If the signature was wrong again", "Someone could have changed the new version on the way. Your IT "
          "contact can find out where the download came from.")),
)
define(
    "update.image-signatures-unchecked", "The signatures of the new version's program files were not checked, "
    "because the openssl program is not installed.", state="action", form="line",
    lead=("The new version's own signature was checked. To check the program files too, install openssl with "
          "the system's package manager before the next update.",),
)
define(
    "update.recovery-key-refused", "The replacement signing key cannot be used", state="action", calm=True,
    lead=("Chronicle installed nothing. To recover the update with a replacement key, you need the key file "
          "that the Chronicle team sent, with the exact fingerprint that came with the key file.",),
    steps=("Check that the key file is a regular file, given with the full folder name, starting with /.",
           "Check that the fingerprint you typed is the fingerprint the Chronicle team sent.",
           ("Run the update with the key file and the fingerprint:",
            "chronicle update {version} --recover-slh-key /full/folder/key.pem FINGERPRINT")),
    why=(("Why Chronicle is strict here", "The replacement key decides which new versions this server trusts. "
          "A key with another fingerprint could come from someone else."), DETAILS_WHY),
)
define(
    "update.install-damaged", "A file of this Chronicle installation is missing or changed", state="action",
    calm=True,
    lead=("Chronicle installed nothing. To update, you need the installation's own key files as the Chronicle "
          "team shipped the key files.",),
    steps=(CONTACT, "Send the copied lines to your IT contact and to your study's Chronicle contact."),
    why=(("Why Chronicle stopped", "Chronicle uses these files to check every new version. If one of the files "
          "was changed, Chronicle could no longer tell a genuine new version from a changed one."), DETAILS_WHY),
)
define(
    "update.fresh-install-required", "This installed version is too old to update", state="action", calm=True,
    lead=("To move from your current version to the new one, you need a fresh installation of Chronicle. "
          "This applies even if the other software on your server is up to date.",),
    steps=("Keep the existing installation, data, keys and backups intact.",
           "Read the fresh installation instructions in [file]{selfhost}/docs/UPGRADE-ROLLBACK.md[/]."),
    why=(NOTHING_CHANGED_WHY,),
)
define(
    "update.downgrade-refused", "Chronicle does not install an older version over a newer one", state="action",
    calm=True,
    lead=("To go back to an older version, you need the rollback command and the safety copy that the last "
          "update made.",),
    steps=("Read the section on rollback in [file]{selfhost}/docs/UPGRADE-ROLLBACK.md[/].",
           ("Then run the rollback, with the folder of the older version and the safety copy:",
            "chronicle rollback --from OLDER_FOLDER --trusted-sha256 FINGERPRINT SAFETY_COPY")),
    why=(("Why a plain update cannot go back", "An older version cannot always read the study's data in the "
          "form that a newer version saved. The rollback puts the data back from the safety copy as well."),),
)
define(
    "update.not-a-release", "This folder is not an installed Chronicle version", state="action",
    lead=("To update, you need to run the command from the installed version.",),
    steps=(("Run the update from any folder:", "chronicle update"),),
    why=(NOTHING_CHANGED_WHY, DETAILS_WHY),
)
define(
    "update.env-missing", "The settings file of this installation is missing", state="action",
    lead=("To update, you need the settings file [file]{path}[/] as a regular file.",),
    steps=(DOCTOR, "If the settings file was moved, put the settings file back in [file]{path}[/]."),
    why=(("Why the settings file matters", "The new version takes the settings of this installation from the "
          "settings file."),),
)
define(
    "update.env-mode-fixed", "The settings file [file]{path}[/] was readable by other accounts. Chronicle made the "
    "settings file readable by this account only.", state="ok", form="line",
)
define(
    "update.pending-before-recovery", "An earlier update has not finished", state="action",
    lead=("To use a replacement signing key, you need to finish the earlier update first.",),
    steps=(UPDATE, ("When that update has finished, run the recovery again:",
                    "chronicle update {version} --recover-slh-key /full/folder/key.pem FINGERPRINT")),
    why=(("Why one at a time", "Two updates at the same time could leave the study's settings half changed."),),
)
define(
    "update.state-changed", "The settings changed while Chronicle was waiting to start the update", state="action",
    calm=True,
    lead=("To update, you need to start the update again.",),
    steps=(UPDATE,),
    why=(("Why Chronicle stopped", "Another Chronicle command changed the settings while this update waited. "
          "The update reads the settings again from the start."),),
)
define(
    "update.handoff-cleared", "An earlier update had prepared a new version that is no longer on this server. "
    "Chronicle starts the update again.", form="line",
)

# --------------------------------------------------------------------------- installing (upgrade)
define(
    "update.changelog", "What changed from version {current} to version {version}", form="heading",
)
define("update.changelog-version", "Version {version}", form="heading")
define("update.changelog-empty", "No notes for this version.", form="text")
define(
    "update.key-changed", "The Chronicle team changed the key that signs new versions. The key of this "
    "installation approved the new key, and the new version installs the new key for the next update.",
    form="text",
)
define(
    "update.retrying", "The earlier update was undone. Chronicle now installs the new version from [file]{candidate}[/] again.",
    form="text",
)
define(
    "update.prepare-repeated", "An earlier update stopped while preparing. Chronicle prepares the settings for the "
    "new version again.", form="line",
)
define(
    "update.settings-note", "Chronicle adjusted a setting for the new version.", form="line",
    lead=("The Details line names the setting.",),
)
define(
    "update.core-network-default", "Chronicle could not read the network ranges of this server. The new version "
    "uses the range {prefix}.0/24.", state="action", form="line",
    lead=("If that range is already used on this server, set [code]CHRONICLE_CORE_PREFIX[/] in the settings file "
          "to the first three numbers of a free private range.",),
)
define(
    "update.monitoring-images", "The monitoring part of the new version could not be downloaded. The update goes "
    "on, and monitoring starts when the download works.", state="action", form="line",
    steps=(("See the state of monitoring later:", "chronicle doctor"),),
)
define(
    "update.volumes-unlisted", "Chronicle could not list the storage areas of this server. If the update were "
    "undone, the storage areas of the new version would stay on this server.", state="action", form="line",
)
define(
    "update.new-major", "This update moves the study's data to a new data store version {new}. Chronicle copies the "
    "data from the safety copy into new storage areas and keeps the version {old} storage areas for automatic recovery.",
    state="action", form="line",
    lead=("After the update finishes, manual rollback across major versions is disabled. Ask your IT contact "
          "to read docs/UPGRADE-ROLLBACK.md before removing any storage listed below.",),
)
define(
    "update.services-unreported", "Chronicle could not read the state of every service of the new version.",
    state="action", form="line",
    steps=(("See the state of every service:", "chronicle doctor"),),
)
define(
    "update.service-failed", "The {service} service stopped with an error. The log of the {service} service follows.",
    state="alarm", form="line",
)
define(
    "update.service-log-saved", "The full log of the {service} service is in [file]{path}[/].", form="line",
)
define(
    "update.logs-unsaved", "Chronicle could not save the logs of the services that stopped.", state="action",
    form="line",
)
define(
    "update.verify-retry", "A check right after the start failed. The services may still be starting, so Chronicle "
    "checks again in {seconds} seconds.", form="line",
)
define(
    "update.verify-unjudged", "{count} checks fail after the update.", state="action", form="line",
    lead=("The checks could not run before the update, so Chronicle cannot tell whether the update caused the "
          "failures, and the update stays installed.",),
    steps=(("See the failed checks:", "chronicle verify"),),
)
define(
    "update.verify-baseline", "{count} checks already failed before this update. These checks do not undo the "
    "update.", state="action", form="line",
    steps=(("See the failed checks:", "chronicle verify"),),
)
define(
    "update.verify-before-unavailable", "The checks could not run before the update. If a check failed after the "
    "update, Chronicle would report the check and keep the update.", state="action", form="line",
)
define(
    "update.verify-before-failed", "{count} checks fail before the update. These checks will not undo the update.",
    state="action", form="line",
)
define(
    "update.verify-failed", "The new version failed checks that passed before the update", state="action",
    lead=("To keep the study running, Chronicle puts the previous version back. The result follows below.",
          "To update later, you need to fix the failed checks that the Details line names."),
    steps=(("After the previous version runs again, see the checks:", "chronicle verify"),),
    why=(("Why Chronicle undoes the update", "Only a check that the update made fail undoes the update. The "
          "previous version passed the same check."), DETAILS_WHY),
)
define(
    "update.database-not-running", "The part of Chronicle that keeps the study's data is not running", state="action",
    calm=True,
    lead=("To update, you need every part of the installed version running and healthy.",),
    steps=(("Start Chronicle:", "chronicle up"), DOCTOR, UPDATE),
    why=(("Why Chronicle stopped", "The update makes a safety copy of the study's data first. The copy needs "
          "the running data store."),),
)
define(
    "update.database-moved", "A settings file of your own keeps the study's data somewhere the new version would "
    "not look", state="action", calm=True,
    lead=("To update, you need to move that choice of storage out of your own settings file first. Nothing "
          "was stopped.",),
    steps=("Read the section on your own settings files in [file]{selfhost}/docs/UPGRADE-ROLLBACK.md[/].", UPDATE),
    why=(("Why Chronicle stopped", "If the new version started without that choice, the new version would serve "
          "an empty data store instead of the study's data."), DETAILS_WHY),
)
define(
    "update.env-mode", "The settings file of the previous version can be read by other accounts", state="action",
    calm=True,
    lead=("To update, you need the settings file [file]{path}[/] readable by this account only.",),
    steps=(("Run the update again. The update makes the settings file private by itself:", "chronicle update"),),
    why=(("Why this matters", "The settings file holds the passwords of this installation."),),
)
define(
    "update.incomplete-elsewhere", "An update that did not finish is recorded for another folder", state="action",
    lead=("To finish that update, you need to run the update from the folder of the previous version or of the "
          "new version.",),
    steps=(("Run the update from the previous version's folder:", "{previous}/chronicle update"),),
    why=(("Why Chronicle stopped", "Only the two versions of the unfinished update know how to finish or undo "
          "that update."),),
)
define(
    "update.upgrade-failed", "The update did not finish", state="action",
    lead=("To know what to do next, you need the result that Chronicle shows below this screen. Chronicle now "
          "checks what the update changed, and puts the previous version back if the previous version was "
          "stopped.",),
    steps=("Read the result below.",),
    why=(DETAILS_WHY,),
)
define(
    "update.nothing-stopped", "The installed version was not stopped and still runs.", state="ok", form="line",
)
define(
    "update.mark-failed-unrecorded", "Chronicle could not note the failure in the record of the update. If undoing "
    "the update were interrupted, the next update would try the new version again.", state="action", form="line",
)
define(
    "update.rollback-incomplete", "The previous version could not be put back completely", state="alarm",
    lead=("To finish, you need to fix the problem in the Details line and then run the update again. Chronicle "
          "keeps the record of the update and the safety copy of the study's data.",),
    steps=("Read the lines above this screen. The lines name what failed.",
           "Read [file]{selfhost}/docs/UPGRADE-ROLLBACK.md[/].",
           ("Then finish the update or the rollback:", "chronicle update"),
           CONTACT, SEND_IT),
    why=(("Why act now", "While the update is unfinished, phones may not be able to send data to this server."),
         DETAILS_WHY),
)
define(
    "update.verified", "Version {version} is installed and checked", state="ok",
    lead=("Chronicle now runs from [file]{candidate}[/].",),
)
define(
    "update.committed-recovered", "The update to [file]{candidate}[/] was already complete. Chronicle finished the "
    "last checks.", state="ok", form="line",
)
define(
    "update.previous-restored", "The previous version runs again", state="ok",
    lead=("Chronicle runs from [file]{previous}[/], with the study's data as the data was before the update.",),
)
define(
    "update.command-target", "Run Chronicle commands as before. The chronicle command in [file]{front}[/] now runs "
    "the new version in [file]{candidate}[/].", form="text",
)
define(
    "update.settings-moved", "The settings file is now [file]{candidate}/.env[/]. Chronicle no longer reads "
    "[file]{front}/.env[/]. Make any change to the settings in the new settings file.", form="text",
)
define(
    "update.candidate-kept", "The update reported a failure, but the new version in [file]{candidate}[/] already "
    "runs this installation. Chronicle keeps the new version.", state="action", form="line",
    steps=(("See the state of this server:", "chronicle doctor"),),
)
define(
    "update.kept-facts", "Before this update, a rollback kept records that the previous version could not store.",
    state="action", form="line",
    lead=("The records are in [file]{path}[/]. Read the section on records the previous version cannot hold in "
          "[file]{selfhost}/docs/UPGRADE-ROLLBACK.md[/].",),
)
define(
    "update.reconcile-not-resumed", "Chronicle could not turn the regular checks of this server back on.",
    state="action", form="line",
    steps=(("See what to fix:", "chronicle doctor"),),
)
define(
    "update.ingress-closed", "Phones cannot send data to this server until the update is finished or undone.",
    state="alarm", form="line",
    lead=("Finishing would put the safety copy of the study's data back. Data that phones sent now would not be "
          "in that copy, so Chronicle keeps the phones waiting.",),
    steps=(("Fix the failure above, then finish:", "chronicle update"),),
)
define(
    "update.ingress-reopen-failed", "Chronicle could not let phones send data again.", state="alarm", form="line",
    steps=(("See what to fix:", "chronicle doctor"),),
)
define(
    "update.recovery-incomplete", "The update could not be finished. Phones can send data again, and the study's "
    "data stays as the data is now.", state="action", form="line",
    steps=(("Fix the failure above, then finish:", "chronicle update"),),
)

# ------------------------------------------------------------------------------- release files
define(
    "release.front-door-moved", "The folder [file]{front}[/] that ran Chronicle commands no longer exists. From now "
    "on, [file]{previous}[/] runs Chronicle commands.", form="line",
)
define(
    "release.local-file-missing", "[file]{relative}[/] is missing or replaced by a link in [file]{previous}[/]. The "
    "update installs the copy of the new version.", state="action", form="line",
)
define(
    "release.local-edit-kept", "[file]{relative}[/] was changed in [file]{previous}[/]. The update installs the copy "
    "of the new version.", state="action", form="line",
    lead=("Your copy, and a list of the differences from the new copy, are in [file]{kept}[/]. Make again any "
          "change you still need. Settings belong in the settings file.",),
)
define(
    "release.superseded", "This folder holds an earlier Chronicle version", state="action",
    lead=("To run Chronicle commands, you need the version that runs this installation, in [file]{owner}[/].",),
    steps=(("Run the command from any folder, for example:", "chronicle status"),),
    why=(("Why Chronicle stopped", "An earlier version run against the newer installation could start the wrong "
          "settings."),),
)
define(
    "release.not-owner", "Another Chronicle folder runs the services of this installation", state="action",
    lead=("To run Chronicle commands, you need the folder that started the services.",),
    steps=(("Run the command from any folder, for example:", "chronicle status"),),
    why=(("Why Chronicle stopped", "A command from another folder could stop or change services that this folder "
          "did not start."), DETAILS_WHY),
)
define(
    "release.timeout-setting", "The setting {name} needs a whole number of seconds above zero", state="action",
    lead=("To go on, you need a value such as 3600 for {name} in the settings file.",),
    steps=("Correct {name} in the settings file.", ("Then check the settings:", "chronicle check")),
    why=(("Why Chronicle stopped", "Chronicle uses {name} as the longest wait for the services to start."),),
)

# ------------------------------------------------------------------------------------- cleanup
define("cleanup.keeping", "Kept: [file]{path}[/]. This version holds settings, private files or running services.",
       state="ok", form="line")
define("cleanup.removing", "Removing [file]{path}[/] and the downloaded files of that version.", form="line")
define("cleanup.would-remove", "Would remove [file]{path}[/] and the downloaded files of that version.", form="line")
define("cleanup.removing-image", "Removing the unused program image {pin}.", form="line")
define("cleanup.would-remove-image", "Would remove the unused program image {pin}.", form="line")
define(
    "cleanup.review", "Nothing was removed yet", state="ok",
    lead=("The list above shows what the cleanup would remove. Chronicle always keeps the version in use, the "
          "version before the version in use, and the newest {count} versions.",),
    steps=(("Remove what the list shows:", "chronicle cleanup --releases-dir {releases} --apply"),),
    steps_title="Next",
)
define(
    "cleanup.nothing", "No old version to remove", state="ok",
    lead=("Every version in [file]{releases}[/] is still needed.",),
)
define(
    "cleanup.incomplete", "Chronicle could not remove every old version after the update.", state="action",
    form="line",
    steps=(("Remove the rest later:", "chronicle cleanup --releases-dir {releases} --apply"),),
)
