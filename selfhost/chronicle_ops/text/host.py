"""Messages of Shared host checks and settings (chronicle_ops/common.py, host_memory.py, host_versions.py, egress.py, cron.py, reconcile.py, setup_env.py, env_migration.py, envfile.py and the smaller modules)."""
from . import define, COPY, SEND_IT  # noqa: F401

# ------------------------------------------------------------------------------------ storage
define(
    "host.storage-low", "This computer does not have enough free space for Chronicle to go on", state="action",
    lead=("Before Chronicle changes anything, you need at least {needed} of free space on the storage that holds "
          "{place}. Chronicle found {free} free.",),
    steps=(
        "Ask your IT contact to free space, or to add storage, on this computer.",
        ("Then check this computer again:", "chronicle check"),
        "When the check passes, run the first command again.",
    ),
    why=(
        ("Why Chronicle checks first", "If the storage filled up while Chronicle was changing something, the "
         "study's data store would stop and would not start again by itself."),
        ("What the Details line shows", "The Details line names the storage, the free space and the free file "
         "entries that Chronicle measured."),
    ),
)

# ------------------------------------------------------------------- unused service storage
define(
    "host.leftover-unchecked", "Chronicle could not check for unused storage that removed services left behind",
    state="action", form="line",
    lead=("Nothing needs to be done now. Unused storage takes up space on this computer until someone removes the "
          "unused storage.",),
    notes=("Your IT contact can list the unused storage with the command at the end of the Details line.",),
)
define(
    "host.leftover-kept", "{count} unused storage areas without a name were left in place", form="line",
    lead=("Chronicle keeps storage that a service asked for by name, so nothing here is removed automatically.",),
    notes=("Your IT contact can list the unused storage with the command at the end of the Details line.",),
)

# --------------------------------------------------------------------------------- memory
define(
    "host.memory-small", "This computer has {gib} GiB of memory, less than the 4 GB Chronicle is sized for",
    state="action", form="line",
    lead=("For a study, you need a computer with 4 GB of memory or more. If the memory ran out, the computer "
          "would stop Chronicle's services.",),
    steps=("Ask your IT contact for a computer with 4 GB of memory or more.",),
)
define(
    "host.memory-services", "The services you chose need more memory than this computer has", state="action",
    lead=("To finish setup, you need {needed} MiB of memory for the services you chose. This computer has "
          "{available} MiB.",),
    steps=(
        ("Run setup again, and answer no to the question about monitoring:", "chronicle setup"),
        "Or ask your IT contact for a computer with more memory.",
    ),
    why=(("Why Chronicle stops here", "If the services needed more memory than the computer has, the computer "
          "would stop services to free memory, and phones could not send data to the study."),),
)
define(
    "host.memory-services-line", "The services in the settings need more memory than this computer has",
    state="action", form="line",
    lead=("Chronicle starts anyway. If the memory ran out, the computer would stop Chronicle's services.",),
    steps=(("To use less memory, run setup again and answer no to the question about monitoring:",
            "chronicle setup"),),
)
define(
    "host.memory-log-buffer", "The log settings could use more memory than this computer keeps free",
    state="action", form="line",
    lead=("Chronicle starts anyway. If many log lines waited at the same time, the computer could "
          "use up the free memory.",),
    steps=("Ask your IT contact to lower the log buffer settings in the settings file.",),
)
define(
    "host.memory-sized-small", "This computer has {mib} MiB of memory, so setup sized Chronicle's services for "
    "a 4 GB computer", form="line",
)
define(
    "host.memory-unrendered", "Setup could not work out how much memory the services need", state="action",
    form="line",
    lead=("[cmd]chronicle check[/] reports the memory the services need.",),
)

# ----------------------------------------------------------------------- runtime versions
define("host.runtime-ok", "{name} {version} has the security fixes Chronicle needs", state="ok", form="line")
define(
    "host.runtime-old", "{name} {version} needs an update", state="action", form="line",
    lead=("To have the current security fixes, you need {name} {minimum} or newer. Chronicle keeps running "
          "until then.",),
    steps=("Ask your IT contact to update {name} from the vendor's own package source.",),
)
define(
    "host.runtime-unknown", "Chronicle could not read the {name} version", state="action", form="line",
    lead=("For the current security fixes, you need {name} {minimum} or newer. Chronicle keeps running.",),
    steps=("Ask your IT contact to check the {name} version.",),
)
define("host.kernel-ok", "The system kernel {version} has the security fixes Chronicle needs", state="ok",
       form="line")
define(
    "host.kernel-old", "The system kernel {version} may need an update", state="action", form="line",
    lead=("For the current security fixes, you need a kernel at or above one of the versions in the Details line, "
          "or a vendor kernel with the same fixes. Chronicle keeps running until then.",),
    steps=("Ask your IT contact to compare this kernel with the vendor's security advisories, or to install a "
           "fixed kernel.",),
)
define(
    "host.versions-unreadable", "Chronicle could not read the versions of the programs that run the services",
    state="action", form="line",
    lead=("Chronicle keeps running. The versions are only checked, never required.",),
    steps=("Ask your IT contact to check the versions against the list in the README, under Requirements.",),
)

# ------------------------------------------------------------------------- architecture
define(
    "host.arch-emulated", "This computer runs Chronicle's programs through emulation, which is slower",
    state="action", form="line",
    lead=("For a study, you need a computer with an x86-64 (amd64) processor. A trial can run here.",),
)
define(
    "host.arch-unchecked", "Chronicle could not check whether this computer can run Chronicle's programs",
    state="action", form="line",
    lead=("If Chronicle's services fail to start with the error \"exec format error\", you need a computer with "
          "an x86-64 (amd64) processor.",),
)
define(
    "host.arch-unsupported", "This computer cannot run Chronicle's programs", state="action",
    lead=("To run Chronicle, you need a computer with an x86-64 (amd64) processor, or a computer with emulation of "
          "that processor turned on.",),
    steps=(
        "Ask your IT contact for a computer with an x86-64 (amd64) processor.",
        "Or ask your IT contact to turn on amd64 emulation (binfmt with QEMU) on this computer.",
        ("Then run setup again:", "chronicle setup"),
    ),
    why=(("Why Chronicle stops here", "Chronicle's programs are built for x86-64 processors only. On this "
          "processor the services would not start."),),
)
define(
    "host.arch-unsupported-line", "This computer cannot run Chronicle's programs", state="alarm", form="line",
    lead=("To run Chronicle, you need a computer with an x86-64 (amd64) processor, or emulation of that processor "
          "turned on.",),
)
define("host.arch-unsupported-warning", "Chronicle could not run a test program on this computer",
       state="action", form="line")

# ------------------------------------------------------------------------- network access
define(
    "host.alert-setting-corrected", "Chronicle corrected one setting in the settings file", form="line",
    lead=("Chronicle sets this setting from the alert address. Nothing else needs to be done.",),
    notes=("The settings file is [file]{file}[/].",),
)
define(
    "host.alert-setting-uncorrected", "Chronicle could not correct one setting in the settings file",
    state="action", form="line",
    lead=("This run uses the correct value. A plain Compose command would use the old value from the settings "
          "file.",),
    notes=("The settings file is [file]{file}[/].",),
)
define(
    "host.alert-address-unreadable", "Chronicle could not read the alert address from the settings file",
    state="action", form="line",
    lead=("Alerts stay in the monitoring dashboard until the settings file can be read.",),
    steps=(("Check the settings file:", "chronicle check"),),
    notes=("The settings file is [file]{file}[/].",),
)
define(
    "host.release-site-unreachable", "This computer cannot reach {host}, which an update needs", state="action",
    form="line",
    lead=("To update Chronicle, you need this computer to reach every address in the list in [file]{doc}[/], "
          "under \"Host destinations\".",),
    steps=("Ask your IT contact to check the name lookup, the firewall and the web proxy of this computer.",
           ("Then run the update again:", "chronicle update")),
)

# --------------------------------------------------------------------------- reconcile
define(
    "reconcile.unavailable", "Chronicle cannot start again by itself after a restart of this computer",
    state="action", form="line",
    lead=("To have Chronicle start again by itself, you need the cron service installed and turned on. Chronicle "
          "keeps running now.",),
    steps=(
        "Ask your IT contact to install and turn on cron (the cron or cronie package).",
        ("Then run this command, which sets up the schedule:", "chronicle up"),
        "Or, to turn the schedule off, set [code]CHRONICLE_RECONCILE_ENABLED=false[/] in the settings file "
        "[file]{file}[/].",
    ),
)
define(
    "reconcile.off-by-default", "Automatic restarts are off on this computer", form="line",
    lead=("Setup turned the schedule off because this computer has no cron service. To turn the schedule on, "
          "install cron, set [code]CHRONICLE_RECONCILE_ENABLED=true[/] in the settings file and run "
          "[cmd]chronicle up[/].",),
)
define(
    "reconcile.schedule-not-installed", "Chronicle is running, but the restart schedule was not set up",
    state="action", form="line",
    lead=("To have Chronicle start again by itself after a restart, you need a working schedule of the account "
          "that runs Chronicle.",),
    steps=("Ask your IT contact to check the schedule with the command [cmd]crontab -l[/].",
           ("Then run this command, which sets up the schedule:", "chronicle up")),
)
define(
    "reconcile.cleared-marker", "Chronicle removed an empty record left by a command that was stopped",
    state="ok", form="line",
    lead=("The record listed no changes, so nothing needs to be done.",),
)
define(
    "reconcile.empty-marker", "An empty record of a stopped command is in the way", state="action",
    lead=("To go on, you need to start Chronicle once. The start removes the empty record.",),
    steps=(("Start Chronicle:", "chronicle up"),
           "Then run the first command again."),
    why=(("Why the record is safe to remove", "The record lists no changes, so the stopped command changed "
          "nothing."),),
)
define(
    "reconcile.incomplete", "An earlier {kind} did not finish", state="action",
    lead=("Before Chronicle starts or changes anything, you need to finish the earlier {kind}.",),
    steps=(
        ("{how}", "{command}"),
        "Then run the first command again.",
    ),
    why=(
        ("Why Chronicle stops here", "The earlier {kind} changed part of this computer and kept a record of each "
         "change. Another command would mix two sets of changes."),
        ("Where the record is", "The record is in [file]{marker}[/]. Do not delete the record."),
    ),
)
define(
    "reconcile.crontab-unreadable", "Chronicle could not read the schedule of this account", state="action",
    lead=("To set up or remove the restart schedule, you need a schedule that the command [cmd]crontab -l[/] can "
          "read.",),
    steps=("Ask your IT contact to check the schedule with the command [cmd]crontab -l[/].",
           "Then run the first command again."),
    why=(("Why Chronicle stops here", "Chronicle changes only the lines of this study in the schedule. Without "
          "reading the schedule first, Chronicle could replace the lines of other programs."),),
)
define(
    "reconcile.crontab-unwritable", "Chronicle could not save the schedule of this account", state="action",
    lead=("To set up or remove the restart schedule, you need a schedule that this account can change.",),
    steps=("Ask your IT contact to check the schedule with the command [cmd]crontab -l[/].",
           "Then run the first command again."),
    why=(("What stays the same", "The schedule is as before. Chronicle keeps running."),),
)
define(
    "reconcile.cache-folder", "Chronicle could not make the folder where cron keeps a copy of the old schedule",
    state="action", form="line",
    lead=("The new schedule is saved anyway. Cron keeps no copy of the old schedule this time.",),
    notes=("The folder is [file]{folder}[/].",),
)
define(
    "reconcile.recovery-pending", "An update is still waiting to be finished", state="action", form="line",
    lead=("To finish the update, you need to run the update again from the release that the update record "
          "names.",),
    steps=(("{how}", "{command}"),),
)

# ----------------------------------------------------------------------- settings file
define(
    "settings.unreadable-line", "Line {line} of the settings file cannot be read", state="action",
    lead=("To run Chronicle, you need every line of the settings file to have the form NAME=value, with each "
          "name once.",),
    steps=(
        "Open the settings file [file]{file}[/] in a plain text editor.",
        "Correct line {line}, or put back the line from your saved copy of the settings.",
        ("Check the settings again:", "chronicle check"),
    ),
    why=(("Why Chronicle stops here", "Chronicle reads each setting exactly as written. A line that Chronicle "
          "cannot read could change how the study's server works."),),
)
define(
    "settings.secret-missing", "A password that the study's data store needs is missing from the settings",
    state="action",
    lead=("To update Chronicle, you need the setting [code]{name}[/] back in the settings file, with the value "
          "the data store already uses.",),
    steps=(
        "Open the settings file [file]{file}[/] in a plain text editor.",
        "Copy the line [code]{name}=…[/] from your saved copy of the settings into the settings file.",
        ("Run the update again:", "chronicle update"),
    ),
    why=(("Why Chronicle cannot make a new one", "The data store checks this password. A new password would not "
          "match, and the services could not open the study's data."),),
)
define(
    "settings.dashboard-password-missing", "The dashboard password is not set", state="action",
    lead=("To update Chronicle, you need a dashboard password. Setup asks for one.",),
    steps=(("Run setup and choose a dashboard password:", "chronicle setup"),
           ("Then run the update again:", "chronicle update")),
    why=(("Why Chronicle stops here", "Without a password, anyone who reaches the dashboard address could sign "
          "in."),),
)
define(
    "settings.migrated", "The update changed one setting in the settings file", form="line",
    lead=("The Details line names the setting and the change.",),
)
define(
    "settings.waiver-question", "Chronicle could not confirm that the study's storage is encrypted",
    form="question",
    lead=("To go on, you need either encrypted storage or a reviewed exception from your institution. Type the "
          "reference of the reviewed exception, for example a risk register number. To stop setup, press "
          "[key]Enter[/] without typing anything.",),
)
define(
    "settings.waiver-required", "Setup stopped: the study's storage is not confirmed as encrypted", state="action",
    lead=("To finish setup, you need encrypted storage for the study's data and backups, or a reviewed exception "
          "from your institution.",),
    steps=(
        "Ask your IT contact to turn on encryption for the storage that holds the study's data and backups.",
        "Or ask the person responsible for the study for the reference of a reviewed exception.",
        ("Then run setup again:", "chronicle setup"),
    ),
    why=(("Why Chronicle asks", "The study's data is about participants. If this computer were stolen, "
          "unencrypted storage could be read by anyone who has the computer."),),
)
define(
    "settings.alert-address-invalid", "The alert address is not an address Chronicle can use", state="action",
    lead=("To save the alert address, you need an address that starts with the letters https and holds no user name, "
          "password, quotes or spaces.",),
    steps=(("Run setup again and type a different address, or leave the address empty:", "chronicle setup"),),
    why=(("Why Chronicle asks for https", "Alerts can name the study's server. An https address keeps the "
          "alerts private on the way."),),
)
define(
    "settings.dashboard-address-invalid", "The dashboard address is not an address Chronicle can use",
    state="action",
    lead=("To save the dashboard address, you need an address that starts with the letters https and a colon, then the name or "
          "number of this computer, a colon and the port number, with nothing after the port.",),
    steps=(("Run setup again and type a different address:", "chronicle setup"),),
    why=(("Why the form matters", "The browser and the dashboard compare this address character by character. "
          "Any extra part would stop the dashboard from loading."),),
)

# --------------------------------------------------------------------------- networks
define(
    "host.network-overlap", "The address range of a Chronicle network is also used by {other}",
    state="action", form="line",
    lead=("To reach every address, you need a free private address range in the setting [code]{setting}[/] of "
          "the settings file.",),
    steps=("Ask your IT contact for a free private address range, and set [code]{setting}[/] to that range in the "
           "settings file.",),
)
define(
    "host.network-unchecked", "Chronicle could not compare the address ranges of this computer's networks",
    state="action", form="line",
    lead=("Chronicle starts anyway. If two networks shared a range, some addresses would not be reachable.",),
)
define(
    "host.network-full", "Chronicle found no free private address range for the study's network", state="action",
    lead=("To finish setup, you need a free private address range for the setting [code]{setting}[/].",),
    steps=(
        "Ask your IT contact for a free private address range.",
        "Set [code]{setting}[/] to that range in the settings file.",
        ("Run setup again:", "chronicle setup"),
    ),
    why=(("Why the range must be free", "If the study's network used a range that another network already uses, "
          "the study's server could not reach the computers in that range."),),
)

# ------------------------------------------------------------------- monitoring viewers
define("monitoring.viewer-added", "The monitoring viewer {viewer} can now sign in", state="ok", form="line")
define("monitoring.viewer-removed", "The monitoring viewer {viewer} was removed", state="ok", form="line")
define("monitoring.viewer-reset", "The password of the monitoring viewer {viewer} was changed", state="ok",
       form="line")
define(
    "monitoring.viewer-failed", "The change to the monitoring viewer did not happen", state="action",
    lead=("To change monitoring viewers, you need the monitoring service to be running and to accept the change.",),
    steps=(("Check the monitoring service:", "chronicle monitoring status"),
           "Then run the first command again."),
    why=(("What stays the same", "The monitoring viewers are as before."),),
)
define(
    "monitoring.viewer-exists", "A monitoring viewer named {viewer} already exists", state="action",
    lead=("To add a viewer, you need a name that no viewer has yet.",),
    steps=(("To give the viewer a new password instead, run:", "chronicle monitoring reset-viewer {viewer}"),),
    why=(("What stays the same", "The viewer {viewer} and the password of {viewer} are as before."),),
)
