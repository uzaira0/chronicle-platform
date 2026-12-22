"""Messages of the selfhost/chronicle launcher: setup, check, up, status, down, logs, monitoring, backup,
reconcile, deletion-status, help, and the shared settings and lock checks."""
from . import define, translated, COPY, SEND_IT  # noqa: F401

DOCTOR = ("Run this command. The command checks this computer and lists anything to fix:", "chronicle doctor")
CHECK_AGAIN = ("Then check again:", "chronicle check")

# ------------------------------------------------------------------------------- help and usage
define(
    "launcher.help", translated("Chronicle commands", "Comandos de Chronicle"), form="text",
    lead=translated((
        "After you install the chronicle command, you can run Chronicle from any folder on this server.",
        "[b]Install and start[/]\n"
        "  [cmd]chronicle setup[/]   Answer a few questions and write the settings file.\n"
        "  [cmd]chronicle storage[/]   Show disks and backup locations. Use storage setup before first start.\n"
        "  [cmd]chronicle passwords[/]   Set up, check or restore a missing copy of backup password 1.\n"
        "  [cmd]chronicle check[/]   Check the settings and this computer without starting anything.\n"
        "  [cmd]chronicle up[/]   Check, then start Chronicle. Add --no-reconcile to start without the "
        "regular schedule.\n"
        "  [cmd]chronicle install-command[/]   Make the chronicle command available from any folder.\n"
        "  [cmd]chronicle verify[/]   Check from outside that only the public parts of Chronicle can be reached. "
        "Add --dashboard-password to also check the dashboard password.\n"
        "  [cmd]chronicle down[/]   Stop Chronicle.",
        "[b]Look after the study[/]\n"
        "  [cmd]chronicle status[/]   Show what is running.\n"
        "  [cmd]chronicle doctor[/]   Check everything and say what to fix. Add --json for a script.\n"
        "  [cmd]chronicle partitions status[/]   Check weekly storage for sensor readings.\n"
        "  [cmd]chronicle logs[/]   Follow the service logs.\n"
        "  [cmd]chronicle backup[/]   Make a backup now and check the backup.\n"
        "  [cmd]chronicle restore[/]   Restore a [file].sql.gz[/] file only. For encrypted backups, see [cmd]chronicle help replacement[/].\n"
        "  [cmd]chronicle deletion-status[/]   Show the progress of a study's data deletion.\n"
        "  [cmd]chronicle monitoring[/]   Manage the private monitoring pages and the people who can see the "
        "pages.",
        "[b]Updates and passwords[/]\n"
        "  [cmd]chronicle update[/]   Install a signed new release, or check for one with --check.\n"
        "  [cmd]chronicle rollback[/]   Go back to the previous release.\n"
        "  [cmd]chronicle cleanup[/]   Review or remove old releases.\n"
        "  [cmd]chronicle rotate-secret[/]   Replace one password or key.\n"
        "  [cmd]chronicle reconcile[/]   Pause or remove the regular schedule.\n"
        "  [cmd]chronicle compose[/]   Run a command for this installation's services.",
        "To see how to type one command, run [cmd]chronicle help COMMAND[/], for example [cmd]chronicle help "
        "restore[/].",
    ), (
        "Una vez instalado, puede ejecutar el comando chronicle desde cualquier carpeta de este servidor.",
        "[b]Instalación e inicio[/]\n"
        "  [cmd]chronicle setup[/]   Responda las preguntas para guardar la configuración.\n"
        "  [cmd]chronicle storage[/]   Consulte los discos y las copias de seguridad. Ejecute chronicle storage setup antes del primer inicio.\n"
        "  [cmd]chronicle passwords[/]   Configure, compruebe o recupere una copia de la contraseña de respaldo 1.\n"
        "  [cmd]chronicle check[/]   Revise la configuración y el equipo sin iniciar servicios.\n"
        "  [cmd]chronicle up[/]   Revise e inicie Chronicle. Agregue --no-reconcile para omitir las tareas programadas.\n"
        "  [cmd]chronicle install-command[/]   Habilite el comando chronicle en cualquier carpeta.\n"
        "  [cmd]chronicle verify[/]   Compruebe desde fuera que solo se puede acceder a las páginas públicas. "
        "Agregue --dashboard-password para comprobar también la contraseña del panel.\n"
        "  [cmd]chronicle down[/]   Detenga Chronicle.",
        "[b]Administración del estudio[/]\n"
        "  [cmd]chronicle status[/]   Consulte los servicios en ejecución.\n"
        "  [cmd]chronicle doctor[/]   Revise el servidor y vea qué corregir. Agregue --json para automatizar la consulta.\n"
        "  [cmd]chronicle partitions status[/]   Revise el almacenamiento semanal de las lecturas de sensores.\n"
        "  [cmd]chronicle logs[/]   Siga los registros de los servicios.\n"
        "  [cmd]chronicle backup[/]   Cree y compruebe una copia de seguridad ahora.\n"
        "  [cmd]chronicle restore[/]   Restaure solo un archivo [file].sql.gz[/]. Para copias cifradas, consulte [cmd]chronicle help replacement[/].\n"
        "  [cmd]chronicle deletion-status[/]   Consulte el avance de la eliminación de datos del estudio.\n"
        "  [cmd]chronicle monitoring[/]   Administre las páginas privadas de monitoreo y quién puede verlas.",
        "[b]Actualizaciones y contraseñas[/]\n"
        "  [cmd]chronicle update[/]   Instale una versión firmada o busque actualizaciones con --check.\n"
        "  [cmd]chronicle rollback[/]   Vuelva a la versión anterior.\n"
        "  [cmd]chronicle cleanup[/]   Revise o elimine versiones anteriores.\n"
        "  [cmd]chronicle rotate-secret[/]   Cambie una contraseña o clave.\n"
        "  [cmd]chronicle reconcile[/]   Pause o elimine las tareas programadas.\n"
        "  [cmd]chronicle compose[/]   Ejecute un comando para los servicios de esta instalación.",
        "Consulte la sintaxis con [cmd]chronicle help COMANDO[/]. Por ejemplo, [cmd]chronicle help restore[/].",
    )),
)
define("storage.data", translated(
    "1. Choose a local folder for study data by number or full name. [key]Enter[/] keeps [code]postgres_data[/]. "
    "[key]Q[/] keeps the current locations.",
    "1. Carpeta para la base de datos (Enter conserva postgres_data): "), form="question")
define("storage.backups", translated(
    "2. Choose a backup folder by number or full name. [key]Enter[/] keeps the default. [key]B[/] goes back.",
    "2. Carpeta para copias (Enter conserva la actual, b vuelve): "), form="question")
define("storage.second", translated(
    "{number}. Choose a second backup folder by number or full name. [key]Enter[/] skips this choice. [key]B[/] goes back.",
    "{number}. Segunda carpeta de copias (Enter omite, b vuelve): "), form="question")
define("storage.confirm", translated(
    "Type [key]yes[/] to create these folders. [key]B[/] goes back. [key]Enter[/] cancels.",
    "Escribe yes para crear las carpetas, b para volver o pulsa Enter para cancelar: "), form="question")
define("launcher.move-pending", "Finish the interrupted storage move", state="action",
       lead=("Before making changes, you need to recover the storage settings.",),
       steps=(("Run the recovery command from the active installation.", "chronicle storage recover"),),
       why=(("Which copy to use", "Starting services before recovery could send new readings to the wrong copy."),))
define("doctor.move-pending", "Finish the interrupted storage move before running other checks.", form="line",
       steps=(("Recover the storage settings.", "chronicle storage recover"),))
define("partitions.ok", "Weekly sensor storage passed the checks", state="ok",
       lead=("Missing weeks  {count}. Studies repaired  {repaired}.",))
define("partitions.alarm", "Check weekly storage for sensor readings", state="alarm",
       lead=("To keep receiving readings, you need to review the storage checks.",
             "Missing weeks  {count}. Studies repaired  {repaired}."),
       steps=(("Check the server.", "chronicle doctor"),
              ("Ask your administrator to review the details before making changes.", None)),
       why=(("Storage checks", "If storage is unavailable, Chronicle may be unable to save new readings."),))
define("launcher.usage", translated("To run chronicle {name}, type the command in this form:",
       "Para ejecutar chronicle {name}, use este formato."), form="text",
       lead=("[cmd]{usage}[/]",))
define("launcher.replacement-invalid", translated(
    "Chronicle could not read the replacement command. Nothing changed.",
    "Chronicle no pudo interpretar el comando de reemplazo. No se hizo ningún cambio."), state="action", form="line")
define("launcher.restore-help", translated(
    "Use chronicle {name} only for [file].sql.gz[/] files.",
    "Use chronicle {name} solo para archivos [file].sql.gz[/]."), form="text",
    lead=translated((
        "For encrypted backups, see [cmd]chronicle help replacement[/].",
        "[cmd]{usage}[/]",
    ), (
        "Para copias cifradas, consulte [cmd]chronicle help replacement[/].",
        "[cmd]{usage}[/]",
    )))
define("launcher.replacement-help", translated(
    "To run chronicle {name}, use disposable rehearsal projects only.",
    "Para ejecutar chronicle {name}, use solo proyectos de prueba desechables."), form="text",
    lead=translated((
        "For a planned transfer, seal permanently closes the source. Use restore only after sealing.",
        "If the source was lost, use offline instead. The replacement stays closed to application traffic.",
        "[cmd]{usage}[/]",
    ), (
        "En un traslado planificado, seal cierra de forma permanente la base de datos de origen y el acceso de la aplicación. Use restore solo después de seal.",
        "Si perdió el servidor de origen, use offline. El nuevo servidor no aceptará conexiones de la aplicación.",
        "[cmd]{usage}[/]",
    )))
define("launcher.usage-forms", translated("To run chronicle {name}, type the command in one of these forms:",
       "Para ejecutar chronicle {name}, use uno de estos formatos."), form="text",
       lead=("[cmd]{usage}[/]",))
define(
    "launcher.usage-error", "Chronicle cannot read this command", state="action",
    lead=("To run chronicle {name}, you need to type the command in the form below.",),
    steps=(("Type the command again, in this form:", "{usage}"),),
    why=(("Why Chronicle stopped", "Chronicle does nothing with a command that Chronicle cannot read exactly, "
          "so a typing mistake cannot change this computer."),),
)
define(
    "launcher.command-unknown", "Chronicle received an unknown command", state="action",
    lead=("To run a command, you need a name from Chronicle's command list.",),
    steps=(("Show the command list:", "chronicle help"),),
    why=(("Why Chronicle stopped", "Exact command names keep a typing mistake from changing the installation."),),
)

# ------------------------------------------------------------------------------- settings file
define(
    "launcher.env-missing", "This installation has no settings file yet", state="action",
    lead=("To run this command, you need the settings file [file]{folder}/.env[/]. Setup writes the settings "
          "file.",),
    steps=(("Run setup:", "{launcher} setup"),),
    why=(("What the settings file does", "Every Chronicle command reads the settings in [file]{folder}/.env[/]. "
          "Without the file, a command could start the study's services with wrong settings."),
         ("If the file is a link", "Chronicle reads only a real file, never a link to a file somewhere else."),),
)
define(
    "launcher.env-mode", "Other accounts on this computer could read the settings file", state="action",
    lead=("To run this command, you need the settings file [file]{file}[/] to be readable by your account only.",),
    steps=(("Run this command:", "chmod 600 {file_command}"),
           "Then run the first command again."),
    why=(("Why Chronicle stopped", "The settings file holds the study's passwords. Another account on this "
          "computer could read the passwords while the file is open to other accounts."),),
)
define("launcher.stopped-above", "Chronicle stopped. The message above says what to do.", state="action",
       form="line")

# ---------------------------------------------------------------------------------- records
for _id, _done in (("ok", "The command itself finished."), ("failed", "The command itself did not finish.")):
    define(
        "launcher.receipt-unwritten-" + _id, "Chronicle could not write the record of this command", state="action",
        form="line",
        lead=(_done + " Chronicle keeps a record of each command in [file]{state}/operator-receipts[/].",),
        steps=("Check that your account can write to that folder and that the computer has free space.",),
    )
define(
    "launcher.leftover-check", "Chronicle could not check for storage that stopped services left behind",
    state="action", form="line",
    steps=(("To list any such storage, run:",
            "docker volume ls --filter dangling=true --filter label=com.docker.volume.anonymous"),),
)

# ------------------------------------------------------------------------------------- check
define("launcher.check.heading", "Checking this computer", form="heading")
define("launcher.check.settings-heading", "Checking the settings", form="heading")
define("launcher.check.bind-ok", "This computer has the address {address} that the setting [code]{name}[/] names.",
       state="ok", form="line")
define(
    "launcher.check.bind-missing", "This computer does not have the address {address} that the setting "
    "[code]{name}[/] names.", state="alarm", form="line",
    lead=("This computer has these addresses: {addresses}",),
    steps=(("Change [code]{name}[/] in [file]{file}[/] to one of these addresses, or answer the setup questions "
            "again:", "chronicle setup"),),
)
define(
    "launcher.check.port-busy", "Another program on this computer already uses port {port}.", state="alarm",
    form="line",
    lead=("Chronicle needs port {port} for the setting [code]{name}[/].",),
    steps=("Stop the other program, or change [code]{name}[/] in [file]{file}[/] to a port that nothing else "
           "uses.",),
)
define(
    "launcher.check.port-busy-any", "Another program on this computer already uses port {port}.", state="alarm",
    form="line",
    lead=("Chronicle needs port {port} for the setting [code]{name}[/]. In this kind of installation Chronicle "
          "listens on every address of this computer, so a program that uses port {port} on any address is in "
          "the way.",),
    steps=("Stop the other program, or move the other program to another port.",),
)
define("launcher.check.subnet-unknown", "Chronicle could not compare the study's internal network range with the "
       "other networks on this computer.", state="action", form="line",
       lead=("If the ranges overlapped, some services could not reach each other.",),
       steps=(("To see the networks, run:", "docker network ls"),))
define("launcher.check.project-ok", "No other installation on this computer uses the name {project}.", state="ok",
       form="line")
define(
    "launcher.check.project-taken", "Another installation on this computer already uses the name {project}.",
    state="alarm", form="line",
    lead=("Starting this installation under the same name would take over the services and the stored data of "
          "the other installation.",),
    steps=("Change [code]COMPOSE_PROJECT_NAME[/] in [file]{file}[/] to a name that nothing else on this computer "
           "uses.",),
)
define(
    "launcher.check.unreadable", "Chronicle's services cannot read some of the installed files.", state="alarm",
    form="line",
    lead=("The files were probably unpacked with settings that keep files private to your account. The first "
          "files are: {files}",),
    steps=(("From the folder [file]{folder}[/], run:", "{repair}"),),
)
define("launcher.check.readable-ok", "Chronicle's services can read the installed files.", state="ok", form="line")
define("launcher.check.clock-ok", "The clock of this computer is set from the network.", state="ok", form="line")
define(
    "launcher.check.clock-unsynced", "The clock of this computer is not set from the network.", state="action",
    form="line",
    lead=("If the clock were wrong, the times that Chronicle records, the certificate checks and the backup "
          "times would be wrong too.",),
    steps=(("Turn on network time:", "sudo timedatectl set-ntp true"),),
)
define(
    "launcher.check.clock-unknown", "Chronicle could not find out whether the clock of this computer is set from "
    "the network.", state="action", form="line",
    steps=(("Check the clock with one of these commands:", "timedatectl status"),),
    notes=("On computers that use chrony, the command is [cmd]chronyc tracking[/].",),
)
define(
    "launcher.check.clock-wait", "This computer can start services before the clock is set.", state="action",
    form="line",
    lead=("When this computer starts, Chronicle could record wrong times until the clock is set.",),
    steps=(("Make this computer wait for the clock at start:", "sudo systemctl enable chrony-wait.service"),),
    notes=("On computers that use systemd-timesyncd, the service is [code]systemd-time-wait-sync.service[/].",),
)
define("launcher.check.storage-ok", "This computer has enough free space for Chronicle.", state="ok", form="line")
define("launcher.check.storage-low", "This computer does not have enough free space for Chronicle.", state="alarm",
       form="line", lead=("The message above names the place that is short of space.",))
define("launcher.check.memory-unknown", "Chronicle could not compare available memory with the service settings.",
       state="action", form="line", steps=(DOCTOR,))
define("launcher.check.versions-unknown", "Chronicle could not read the versions of the programs that run its services.",
       state="action", form="line", steps=(DOCTOR,))
define("launcher.check.tools-ok", "The programs Chronicle needs are installed: curl, openssl, python3.", state="ok",
       form="line")
define(
    "launcher.check.tools-missing", "Some programs that Chronicle needs are not installed: {tools}.", state="alarm",
    form="line",
    steps=("Install the programs with the package tool of this computer, for example apt, dnf or brew.",),
)
define("launcher.check.backup-encryption", "Chronicle cannot confirm that the backups are kept encrypted.",
       state="alarm", form="line",
       steps=(("The message above says why. To confirm the storage or record a reviewed exception, run setup "
               "again:", "chronicle setup"),))
define("launcher.check.data-encryption", "Chronicle cannot confirm that the study's data is kept encrypted.",
       state="alarm", form="line",
       steps=(("The message above says why. To confirm the storage or record a reviewed exception, run setup "
               "again:", "chronicle setup"),))
define("launcher.check.compose-ok", "The tool that starts Chronicle's services is new enough.", state="ok",
       form="line")
define(
    "launcher.check.compose-old", "The tool that starts Chronicle's services is too old.", state="alarm",
    form="line",
    steps=("Install the newest version of the tool that the Details line names.",),
)
define(
    "launcher.check.no-alert-webhook", "Alerts go to this computer's system log only.", form="line",
    lead=("No alert address is set, so the regular schedule writes alerts to the system log of this computer.",),
    steps=(("To read the alerts, run:", "journalctl -t chronicle"),),
    notes=("To send alerts to a person as well, set [code]CHRONICLE_ALERT_WEBHOOK_URL[/] "
           "(docs/MONITORING-RUNBOOK.md).",),
)
define("launcher.check.contract-ok", "The internal settings of this release are complete.", state="ok", form="line")
define(
    "launcher.check.contract-drift", "The internal settings of this release do not match what the release expects.",
    state="alarm", form="line",
    steps=(("To see the details, run from the folder [file]{folder}[/]:", "./verify-config.sh"),),
)
define(
    "launcher.check.host-failed", "This computer is not ready to run Chronicle", state="action",
    lead=("To start Chronicle, you need to fix each item marked ✖ above.",),
    steps=("Fix each item marked ✖ above. Each item says what to change.", CHECK_AGAIN),
    why=(("Why Chronicle checks first", "Chronicle checks this computer before starting anything, so a problem is "
          "found here and not in the middle of a start."),),
)
define(
    "launcher.check.settings-failed", "The settings are not ready yet", state="action",
    lead=("To start Chronicle, you need to fix each setting marked ✖ above.",),
    steps=("Fix each setting marked ✖ above, in the settings file [file]{file}[/].", CHECK_AGAIN),
    why=(("Why Chronicle checks first", "Chronicle refuses settings that could expose the study's data or keep "
          "the services from starting."),),
)
define(
    "launcher.check.passed", "The settings and this computer are ready", state="ok",
    lead=("Every check passed. Nothing was started.",),
    steps=(("Start Chronicle:", "chronicle up"),),
)

# ---------------------------------------------------------------------- address questions (setup)
define("launcher.ask.address", "Address [{default}]: ", form="text")
define("launcher.ask.ipv4", "Type an address of four numbers separated by dots, for example 10.0.0.5.",
       state="alarm", form="line")
define("launcher.ask.one-address", "Type one address of this computer. 0.0.0.0 means every address, and this "
       "setting does not allow every address.", state="alarm", form="line")
define("launcher.ask.not-here", "This computer does not have the address {address}.", state="alarm", form="line",
       lead=("This computer has these addresses: {addresses}",))

# --------------------------------------------------------------------------------------- setup
define(
    "launcher.setup.no-signing-key", "Setup cannot read the release signing key", state="action",
    lead=("To install Chronicle, you need the release signing key [file]{folder}/release-signing.pub[/] that "
          "came with this release.",),
    steps=("Unpack the release again from the file that your study's Chronicle contact sent, then run setup "
           "again.",),
    why=(("Why the key matters", "The key proves that later updates come from the same publisher as this "
          "release."),),
)
define(
    "launcher.setup.fingerprint", "Compare the release fingerprint before you go on", state="action",
    lead=("To install Chronicle safely, you need this fingerprint to match the fingerprint that your study's "
          "Chronicle contact sent you separately, by email or message:",
          "[code]{fingerprint}[/]"),
    steps=("Compare the two fingerprints character by character.",
           "If the two fingerprints match, answer the questions below.",
           "If the two fingerprints differ, do not answer the questions below. Tell your study's Chronicle contact, "
           "and do not install this release."),
    why=(("Why compare", "A matching fingerprint shows that this release comes from the Chronicle publisher "
          "and was not changed on the way to you."),),
)
define(
    "launcher.setup.overwrite", "This installation already has settings", form="question",
    lead=("Setup can keep the settings file [file]{file}[/], or ask the setup questions again and write new "
          "settings. Passwords and keys in the settings file are kept either way.",),
    keys=(("y", "Ask the setup questions again. Setup first keeps a copy of the current settings file in the same "
                "folder."),
          ("N", "Keep the current settings. Pressing Enter chooses this answer.")),
)
define("launcher.setup.overwrite-prompt", "Answer [y/N]: ", form="text")
define("launcher.setup.kept", "Setup kept the current settings. Nothing was changed.", state="ok", form="line")
define("launcher.setup.keeping-secrets", "Setup keeps the current passwords and keys.", state="ok", form="line",
       lead=("Changing a password without warning could lock out the study's services, the enrolled phones, the "
             "monitoring pages or the researchers.",),
       steps=(("To change one password or key later, use:", "chronicle rotate-secret"),))
define("launcher.setup.heading", "Chronicle setup", form="heading")
define(
    "launcher.setup.mode", "How will this server be used?", form="question",
    keys=(("1", "A server behind your institution's load balancer, which handles HTTPS (recommended)"),
          ("2", "A server that handles HTTPS itself, with a certificate that you already have"),
          ("3", "A trial on this computer, with test phones on the same wifi (no domain name needed)")),
)
define("launcher.setup.choice-prompt", "Choice [{default}]: ", form="text")
define(
    "launcher.setup.trial-address", "Which address of this computer can the test phones reach?", form="question",
    lead=("This computer has these addresses: {addresses}",
          "Choose the address on the same wifi network as the test phones."),
)
define(
    "launcher.setup.trial-no-address", "Setup found no address that the test phones could use", state="action",
    lead=("To run a trial, you need an address of this computer on the same wifi network as the test phones.",),
    steps=("Connect this computer to the same wifi network as the test phones.", ("Then run setup again:",
           "chronicle setup")),
    why=(("Why an address is needed", "The test phones connect to Chronicle through this address."),),
)
define(
    "launcher.setup.trial-ipv4", "A trial needs an address of four numbers", state="action",
    lead=("To run a trial, you need an address of four numbers separated by dots, for example 192.168.1.20.",),
    steps=(("Run setup again and type such an address:", "chronicle setup"),),
    why=(("Why", "The trial certificate covers only this kind of address."),),
)
define(
    "launcher.setup.trial-loopback", "The test phones cannot reach the address {address}", state="action",
    lead=("To run a trial, you need an address that the test phones can reach. The address {address} works only "
          "on this computer itself.",),
    steps=(("Run setup again and choose one of the other addresses:", "chronicle setup"),),
    why=(("Why", "The test phones connect to Chronicle over the wifi network."),),
)
define(
    "launcher.setup.trial-not-here", "This computer does not have the address {address}", state="action",
    lead=("To run a trial, you need one of the addresses of this computer: {addresses}",),
    steps=(("Run setup again and choose one of those addresses:", "chronicle setup"),),
    why=(("Why", "The test phones connect to Chronicle through an address that this computer has."),),
)
define(
    "launcher.setup.trial-public", "The address {address} can be reached from the internet", state="action",
    lead=("To run a trial, you need a private address on the local network. For a public server, choose 1 or 2 "
          "at the first setup question.",),
    steps=(("Run setup again:", "chronicle setup"),),
    why=(("Why", "A trial certificate is meant for your own test phones. Study participants would need a "
          "certificate that phones trust without extra steps."),),
)
define(
    "launcher.setup.hostname", "Which public name do the participants' phones use?", form="question",
    lead=("Type the public internet name of this server, for example chronicle.example.org.",),
)
define("launcher.setup.hostname-prompt", "Public name [{default}]: ", form="text")
define(
    "launcher.setup.hostname-missing", "Setup needs a public name for this server", state="action",
    lead=("To set up a public server, you need the internet name that the participants' phones will use.",),
    steps=(("Run setup again and type the name:", "chronicle setup"),),
    why=(("Why", "The phones connect to Chronicle through this name."),),
)
define(
    "launcher.setup.hostname-not-public", "{domain} is not a public internet name", state="action",
    lead=("To set up a public server, you need a name or address that can be reached from the internet. For a "
          "trial on this network, choose 3 at the first setup question.",),
    steps=(("Run setup again:", "chronicle setup"),),
    why=(("Why", "The participants' phones connect from anywhere, so the name must work on the internet."),),
)
define(
    "launcher.setup.lb-address", "Which address of this computer will the load balancer connect to?",
    form="question",
    lead=("This computer has these addresses: {addresses}",
          "Choose 127.0.0.1 only if the load balancer runs on this same computer."),
)
define(
    "launcher.setup.dashboard-address", "Which address should the dashboard use?", form="question",
    lead=("The researchers' dashboard is always kept off the public internet. Type the address of your VPN or "
          "management network, for example 10.0.0.5.",
          "Press Enter to keep 127.0.0.1. Each researcher then reaches the dashboard through an SSH tunnel from "
          "the researcher's own computer."),
)
define("launcher.setup.origin-prompt", "Public HTTPS address [{default}]: ", form="text")
define("launcher.setup.origin-invalid", "Type an address that starts with https:// and has a public name, with "
       "nothing after the name.", state="alarm", form="line",
       lead=("For example, the public name chronicle.example.org gives the address https://chronicle.example.org "
             "as the answer.",))
define("launcher.setup.origin-required", "Setup needs the public HTTPS address", state="action",
       lead=("To set up a public server, you need to type the public HTTPS address of this server.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "The phones and the enrollment links use this address."),))
define("launcher.setup.http-prompt", "Does the load balancer also send plain HTTP to this server? (true or "
       "false) [{default}]: ", form="text")
define("launcher.setup.http-invalid", "The answer must be true or false", state="action",
       lead=("To finish setup, you need to answer the question about plain HTTP with true or false.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle accepts only an exact answer, so a typing mistake cannot open the server to plain "
             "HTTP."),))
define("launcher.setup.lb-sources-prompt", "Addresses of the load balancer, as network ranges [{default}]: ",
       form="text")
define("launcher.setup.lb-sources-required", "Setup needs the addresses of the load balancer", state="action",
       lead=("To set up a server behind a load balancer on another computer, you need the network ranges that "
             "the load balancer connects from, for example 10.0.0.0/24.",),
       steps=("Ask your IT contact for the load balancer's addresses.", ("Run setup again:", "chronicle setup")),
       why=(("Why", "Chronicle trusts the participants' addresses only when a request comes from the load "
             "balancer's own addresses."),))
define("launcher.setup.pool-prompt", "Which network ranges may send phone traffic to this server? Type - for any "
       "[{default}]: ", form="text")
for _id, _title in (("pool", "Setup cannot read the network ranges that may send phone traffic"),
                    ("lb", "Setup cannot read the network ranges of the load balancer"),
                    ("dashboard", "Setup cannot read the network ranges that may open the dashboard")):
    define("launcher.setup.ranges-invalid-" + _id, _title, state="action",
           lead=("To finish setup, you need network ranges such as 10.0.0.0/24, separated by spaces.",),
           steps=(("Run setup again:", "chronicle setup"),),
           why=(("Why", "Chronicle uses these ranges to decide who may connect, so each range must be exact."),))
define(
    "launcher.setup.lb-headers", "What the load balancer must do", form="text",
    lead=("The load balancer must replace the [code]X-Forwarded-Proto[/] header with https. Sending the "
          "participant's address in [code]X-Forwarded-For[/] is optional.",
          "If the load balancer replaced the participant's address and sent no [code]X-Forwarded-For[/], Chronicle "
          "would see every phone as the load balancer's address."),
)
define("launcher.setup.lb-port-prompt", "Port that the load balancer sends phone traffic to [{default}]: ",
       form="text")
define("launcher.setup.lb-port-invalid", "The port must be a whole number from 1 to 65535", state="action",
       lead=("To finish setup, you need the port number that the load balancer sends phone traffic to.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle listens on exactly this port for the load balancer."),))
define("launcher.setup.pool-tls", "Chronicle encrypts the connection from the load balancer.", form="line",
       lead=("The load balancer must trust the certificate [file]{file}[/], which [cmd]chronicle up[/] makes.",))
define("launcher.setup.lb-body-prompt", "Largest request the load balancer allows, in bytes [{default}]: ",
       form="text")
define("launcher.setup.lb-idle-prompt", "Load balancer idle time limit, in seconds [{default}]: ", form="text")
define("launcher.setup.lb-header-prompt", "Largest request header the load balancer allows, in bytes [{default}]: ",
       form="text")
define("launcher.setup.lb-limits-number", "The load balancer limits must be whole numbers", state="action",
       lead=("To finish setup, you need to type each load balancer limit as a whole number.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle compares these numbers with what the phones need."),))
define("launcher.setup.lb-limits-low", "The load balancer limits are too low for the phones", state="action",
       lead=("To receive the phones' uploads, you need a load balancer that allows requests of {body} bytes, "
             "headers of {headers} bytes and {idle} seconds of idle time.",),
       steps=("Ask your IT contact to raise the load balancer limits.", ("Run setup again:", "chronicle setup")),
       why=(("If the limits stayed lower", "The load balancer would cut off large uploads from the phones, and "
             "the phones would have to send the same data again."),))
define("launcher.setup.researcher-note", "Researchers who use an SSH tunnel reach the dashboard through the "
       "internal gateway address of Chronicle. The suggested ranges already include that address.", form="text")
define("launcher.setup.researcher-prompt", "Network ranges that may open the dashboard [{default}]: ", form="text")
define("launcher.setup.researcher-origin-prompt", "Dashboard HTTPS address [{default}]: ", form="text")
define("launcher.setup.researcher-origin-invalid", "The dashboard address must start with https://",
       state="action",
       lead=("To finish setup, you need a dashboard address such as https://10.0.0.5:8081 that starts with https.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "The dashboard is always encrypted."),))
define("launcher.setup.schedule-failed", "Setup could not prepare the regular schedule", state="action",
       lead=("To finish setup, you need the regular schedule of this computer to work. The message above says "
             "what is missing.",),
       steps=("Fix the problem that the message above names.", ("Run setup again:", "chronicle setup")),
       why=(("What the schedule does", "The schedule restarts Chronicle after this computer starts and checks "
             "Chronicle regularly."),))
define(
    "launcher.setup.dashboard-password", "Choose the dashboard password", form="question",
    lead=("Use at least 16 characters. What you type is not shown and is never stored: Chronicle keeps only a "
          "scrambled form of the password.",),
)
define("launcher.setup.password-prompt", "Dashboard password: ", form="text")
define("launcher.setup.password-confirm", "Type the dashboard password again: ", form="text")
define("launcher.setup.password-mismatch", "The two dashboard passwords are different", state="action",
       lead=("To set the dashboard password, you need to type the same password twice.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why twice", "Typing the password twice catches a typing mistake that nobody can see on the "
             "screen."),))
define("launcher.setup.password-short", "The dashboard password is shorter than 16 characters", state="action",
       lead=("To set the dashboard password, you need at least 16 characters.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why 16 characters", "A long password is much harder to guess."),))
define("launcher.setup.hashing", "Preparing the dashboard password…", form="text")
define("launcher.setup.hash-failed", "Setup could not prepare the dashboard password", state="action",
       lead=("To prepare the password, you need the program that runs Chronicle's services to be working.",),
       steps=(("Check that the program is running:", "docker info"),
              ("Run setup again:", "chronicle setup")),
       why=(("Why the program is needed", "Setup scrambles the password with a small program that runs in the "
             "same way as Chronicle's services."),))
define("launcher.setup.yes-no-prompt", "Answer yes or no [{default}]: ", form="text")
define("launcher.setup.monitoring-answer", "Setup needs yes or no", state="action",
       lead=("To finish setup, you need to answer the monitoring question with yes or no. The answer was "
             "\"{answer}\".",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle accepts only a clear answer."),))
define(
    "launcher.setup.monitoring", "Turn on private monitoring?", form="question",
    lead=("Monitoring shows charts of how Chronicle is running and a cleaned copy of the service logs, on a "
          "private page that only people you add can open.",),
)
define(
    "launcher.setup.grafana-address", "Which private address should the monitoring pages use?", form="question",
    lead=("Use 127.0.0.1 for an SSH tunnel, or your VPN or management address for the people who view the "
          "pages.",),
)
define("launcher.setup.metrics-prompt", "Keep the charts for how many days, for example 30d [{default}]: ",
       form="text")
define("launcher.setup.logs-prompt", "Keep the cleaned logs for how many days, for example 365d [{default}]: ",
       form="text")
define("launcher.setup.metrics-days-invalid", "Setup needs a number of whole days, such as 30d", state="action",
       lead=("To finish setup, you need to say how long to keep the charts, as whole days followed by d, for "
             "example 30d.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle reads the number of days exactly."),))
define("launcher.setup.logs-days-invalid", "Setup needs a number of whole days, such as 365d", state="action",
       lead=("To finish setup, you need to say how long to keep the cleaned logs, as whole days followed by d, for "
             "example 365d.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle reads the number of days exactly."),))
define("launcher.setup.webhook", "Optional: an HTTPS address that receives alerts", form="question",
       lead=("Press Enter to keep the current alert address, or to set none. What you type is not shown.",))
define("launcher.setup.webhook-prompt", "Alert address: ", form="text")
define("launcher.setup.webhook-invalid", "The alert address was not saved.", state="alarm", form="line",
       lead=("Type an address that starts with the letters https, with no user name, password, quotes or spaces. "
             "An address that starts with http is allowed only on this computer itself. Or press Enter to set none.",))
define(
    "launcher.setup.retention", "How long should the backups be kept?", form="question",
    lead=("Answer with a number, or with [code]all[/] to keep every backup of that kind. 0 keeps only the newest "
          "backup of that kind.",),
)
define("launcher.setup.retention-daily", "Daily backups, in days", form="text")
define("launcher.setup.retention-weekly", "Weekly backups, in weeks", form="text")
define("launcher.setup.retention-monthly", "Monthly backups, in months", form="text")
define("launcher.setup.retention-safety", "Safety backups made before an update or a restore, in days",
       form="text")
define("launcher.setup.retention-kept", "{label} [{value}, kept from the current settings]: ", form="text")
define("launcher.setup.retention-default", "{label} [{value}, the usual value]: ", form="text")
define("launcher.setup.retention-plain", "{label}: ", form="text")
define("launcher.setup.retention-missing", "Setup needs an answer for {label}", state="action",
       lead=("To finish setup, you need to say how long to keep {label}: a number, or all.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why there is no automatic answer", "Chronicle removes old backups only as you decide here."),))
define("launcher.setup.retention-invalid-days", "Setup cannot read the answer for {label}", state="action",
       lead=("To finish setup, you need the answer all, or a whole number of days from 1 to 9999.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle removes old backups only as you decide here, so the answer must be exact."),))
define("launcher.setup.retention-invalid", "Setup cannot read the answer for {label}", state="action",
       lead=("To finish setup, you need the answer all, or a whole number such as 0, 4 or 7.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle removes old backups only as you decide here, so the answer must be exact."),))
define("launcher.setup.project-taken", "Another Chronicle installation on this computer is called {project}",
       form="question",
       lead=("This installation needs a separate name. If two installations shared a name, the new one would take "
             "over the services and the stored data of the other.",))
define("launcher.setup.project-prompt", "Name for this installation [{default}]: ", form="text")
define("launcher.setup.project-invalid", "The installation name can use only small letters, digits, - and _",
       state="action",
       lead=("To finish setup, you need a name such as chronicle-study-2.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "The name becomes part of the names of Chronicle's services, which allow only these "
             "characters."),))
define("launcher.setup.project-also-taken", "The name {project} is also used by another installation",
       state="action",
       lead=("To finish setup, you need a name that nothing else on this computer uses.",),
       steps=(("Run setup again and choose another name:", "chronicle setup"),),
       why=(("Why", "Two installations with one name would share the stored data."),))
define("launcher.setup.no-subnet", "Setup could not find a free internal network range", state="action",
       lead=("To finish setup, you need an internal network range that no other program on this computer uses.",),
       steps=(("To see the networks in use, run:", "docker network ls"),
              "Remove networks that nothing uses any more, or ask your IT contact.",
              ("Run setup again:", "chronicle setup")),
       why=(("Why", "Chronicle's services talk to each other over a separate private network range."),))
define("launcher.setup.subnet-chosen", "The internal network range {subnet} is free. Setup uses that range.",
       state="ok", form="line")
define("launcher.setup.ports-chosen", "Ports {http} and {internal} are free on this computer. Setup uses those "
       "ports.", state="ok", form="line")
define("launcher.setup.grafana-port-chosen", "Port {port} is free for the monitoring pages. Setup uses that port.",
       state="ok", form="line")
define("launcher.setup.trial-ports-chosen", "Ports {https} and {http} are free for the trial. Setup uses those "
       "ports.", state="ok", form="line")
define("launcher.setup.lb-port-taken", "Port {port} on {address} is already in use", state="action",
       lead=("To receive phone traffic from the load balancer, you need a free port. Change the load balancer and "
             "this setup together.",),
       steps=("Choose a free port with your IT contact.", ("Run setup again:", "chronicle setup")),
       why=(("Why", "Chronicle listens on exactly the port that the load balancer sends to."),))
define("launcher.setup.no-port", "Setup found no free port near {port}", state="action",
       lead=("To finish setup, you need a free port near {port}.",),
       steps=("Stop programs that you do not need, or ask your IT contact which ports are free.",
              ("Run setup again:", "chronicle setup")),
       why=(("Why", "Each part of Chronicle listens on a separate port."),))
define("launcher.setup.env-changed", "The settings file changed while setup was running", state="action",
       lead=("To finish setup, you need to run setup again. Setup did not write the settings file, so the change "
             "made meanwhile is kept.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("What happened", "Another Chronicle command, for example a password change, wrote the settings file "
             "after setup read the file. Writing now would undo that command's change."),))
define("launcher.setup.write-failed", "Setup could not write the settings file", state="action",
       lead=("To finish setup, you need to be able to write to [file]{folder}[/].",),
       steps=("Check that your account can write to that folder and that the computer has free space.",
              ("Run setup again:", "chronicle setup")),
       why=(("Why", "Setup writes every answer to the settings file in one go, so a half-written file is never "
             "used."),))
define("launcher.setup.storage-unconfirmed", "Setup needs a decision about storage encryption", state="action",
       lead=("To finish setup, you need to confirm that the study's data is stored encrypted, or record a "
             "reviewed exception. The message above says what is missing.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "The study's data includes participant data, which must be stored encrypted."),))
define("launcher.setup.footprint-failed", "Setup could not estimate how much space the backups will use",
       state="action",
       lead=("To finish setup, you need the backup folder [file]{folder}[/] to be readable.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Chronicle warns before the backups could fill the computer."),))

# ------------------------------------------------------------------------- setup: final screen
define(
    "launcher.setup.passwords-needed", "Save the backup passwords before starting Chronicle", state="action",
    lead=("Setup wrote the settings file [file]{file}[/]. {credentials}",
          "To use encrypted backups, you need to save both backup passwords."),
    steps=(("Save the passwords in a private terminal window.", "{launcher} passwords setup"),),
    why=(("Restoring a backup", "If the server stops working, either password can open the backups."),),
)
define(
    "launcher.setup.done", "Setup is finished", state="ok",
    lead=("Setup wrote the settings file [file]{file}[/]. {credentials}",),
    steps=(("Start Chronicle:", "{launcher} up"),),
)
define("launcher.setup.credentials-kept", "The current passwords and keys were kept.", form="text")
define("launcher.setup.credentials-both", "The current passwords and keys were kept, and the missing ones were "
       "made.", form="text")
define("launcher.setup.credentials-new", "New passwords and keys were made.", form="text")
define(
    "launcher.setup.dashboard-login", "Dashboard sign-in", form="line",
    lead=("Researchers sign in with the dashboard password that you just chose. Chronicle keeps only a scrambled "
          "form of the password, so nobody can read the password back from this computer.",
          "The researchers' browsers need to trust the certificate [file]{file}[/], which [cmd]chronicle up[/] "
          "makes. That certificate is valid only for the dashboard's own addresses."),
)
define(
    "launcher.setup.dashboard-tunnel", "Open the dashboard from your computer",
    steps=(("On your computer, open a terminal, run this command and keep the window open:",
            "ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:{port}:{bind}:{port} {host}"),
           "In your browser, open [file]{dashboard}[/] to sign in.",
           "If the browser shows a certificate or privacy warning, use the dashboard "
           "certificate named above. Ask your IT contact if the browser still shows a warning."),
)
define(
    "launcher.setup.dashboard-direct", "Open the dashboard on the private network",
    steps=("Connect to the VPN or management network.",
           "In your browser, open [file]{dashboard}[/] to sign in.",
           "If the browser shows a certificate or privacy warning, use the dashboard "
           "certificate named above. Ask your IT contact if the browser still shows a warning."),
)
define(
    "launcher.setup.monitoring-summary", "Monitoring", form="line",
    lead=("Charts are kept for {metrics} and cleaned logs for {logs}. The monitoring pages will be at this address:",
          "[file]https://{address}:{port}[/]"),
    steps=(("After Chronicle starts, add each person who views the pages:", "chronicle monitoring add-viewer NAME"),),
    notes=("docs/MONITORING-RUNBOOK.md, section \"Where alerts go\", explains delivery and testing.",),
)
define("launcher.setup.alerts-webhook", "Alerts go to the alert address that you saved.", form="line",
       lead=("Send a test alert from the monitoring pages and check that the test arrives before you rely on "
             "alerts.",))
define("launcher.setup.alerts-syslog", "Alerts go to this computer's system log.", form="line",
       lead=("No alert address is set. The regular schedule writes alerts to the system log, where "
             "[cmd]journalctl -t chronicle[/] shows the alerts. To send alerts to a person as well, set "
             "[code]CHRONICLE_ALERT_WEBHOOK_URL[/] in [file]{file}[/].",))
define("launcher.setup.alerts-nowhere", "Alerts would reach nobody.", state="action", form="line",
       lead=("No alert address is set and the regular schedule is off on this computer.",),
       steps=("Set [code]CHRONICLE_ALERT_WEBHOOK_URL[/] in [file]{file}[/], or install and turn on cron, set "
              "[code]CHRONICLE_RECONCILE_ENABLED=true[/] in the same file, and run [cmd]chronicle up[/].",))
define(
    "launcher.setup.enrollment", "Phone enrollment", form="line",
    lead=("Server address for the phones: [file]{url}[/]",
          "Make a one-time enrollment link in the dashboard for each phone. The app exchanges the link for a key of "
          "that phone alone, so no shared password is copied into the app."),
)
define("launcher.setup.own-tls", "Put the certificate files cert.pem and key.pem in [file]{folder}[/] before you "
       "start Chronicle.", state="action", form="line")
define(
    "launcher.setup.trial", "This is a trial installation", state="action", form="line",
    lead=("The dashboard will be on this computer only, at this address:", "[file]{dashboard}[/]",
          "The trial certificate is signed by a certificate authority that exists only in this installation, so "
          "each test phone has to install that authority first. After [cmd]chronicle up[/], scan the QR code that "
          "the command shows.",
          "Do not ask study participants to install the authority. For a real study, run [cmd]chronicle setup[/] "
          "again and choose 1 or 2."),
)
define(
    "launcher.setup.install-command", "Install the chronicle command for this server?", form="question",
    lead=("With the command installed, you can type [cmd]chronicle up[/], [cmd]chronicle doctor[/] and the other "
          "commands from any folder, and the command always runs the release that runs this study. Installing "
          "puts a small file in [file]/usr/local/bin/chronicle[/] and may ask for your administrator password.",),
    keys=(("Y", "Install the command. Pressing Enter chooses this answer."),
          ("n", "Do not install the command now.")),
)
define("launcher.setup.install-prompt", "Answer [Y/n]: ", form="text")
define("launcher.setup.command-installed", "The chronicle command is installed in /usr/local/bin/chronicle.",
       state="ok", form="line")
define(
    "launcher.setup.command-stale", "The existing command needs to be checked", state="action",
    lead=("To run commands for this server, you need to use this release's Chronicle file while an administrator "
          "checks [file]/usr/local/bin/chronicle[/].",),
    steps=(("For example, check this installation:", "{launcher} doctor"),
           "Ask your administrator to check the existing command and move the old file to a different folder.",
           ("Then install the current command:", "{launcher} install-command")),
    why=(("Why Chronicle stopped", "Replacing the command could remove a file that someone else just installed."),),
)
define("launcher.setup.command-owner-unknown", "Chronicle could not check which installation is running",
       state="action", lead=("To install the command, you need the program that manages Chronicle's services to "
                             "answer on this computer.",),
       steps=("Check that the service manager is running.", ("Then run this check:", "docker info")),
       why=(("Why Chronicle checks", "The system-wide command must point to the installation that runs here."),))
define(
    "launcher.setup.command-missing", "The chronicle command is not installed.", state="action", form="line",
    lead=("Until the command is installed, run each Chronicle command with the full name of this release's "
          "launcher instead of [cmd]chronicle[/], for example [cmd]{launcher} up[/].",),
    steps=(("To install the command later, run:", "{launcher} install-command"),),
)
define(
    "launcher.setup.command-other", "/usr/local/bin/chronicle belongs to another program or installation.",
    state="action", form="line",
    lead=("Chronicle left the existing entry in place. Run each Chronicle command with the full name of this release's "
          "launcher, for example [cmd]{launcher} up[/].",),
    notes=("Chronicle found this at /usr/local/bin/chronicle: {other}",),
)

# ------------------------------------------------------------------------------- source images
define("launcher.source.not-git", "This folder is a copy of the Chronicle source without its parts", state="action",
       lead=("To build Chronicle from source, you need a git copy of the repository with the parts {missing}. "
             "Otherwise, use a published release.",),
       steps=("Use a published Chronicle release, or clone the repository again with the parts.",),
       why=(("Why", "The source folders {missing} are empty, and only git can fill those folders."),))
define("launcher.source.fetching", "Getting the source of {missing}. This happens on the first start only.",
       form="text")
define("launcher.source.fetch-failed", "Chronicle could not get the source of {missing}", state="action",
       lead=("To build Chronicle from source, you need the parts of the repository.",),
       steps=(("From the top folder of the repository, run:", "git submodule update --init"),
              ("Then start Chronicle again:", "chronicle up")),
       why=(("Why", "The build reads files from each part."),))
define("launcher.source.still-empty", "The source folder {missing} is still empty", state="action",
       lead=("To build Chronicle from source, you need the files of {missing}.",),
       steps=(("From the top folder of the repository, run:", "git submodule update --init --recursive"),),
       why=(("Why", "The build reads files from each part."),))
define("launcher.source.needs-git", "Source builds need a git copy of the repository", state="action",
       lead=("To label a source build with the exact source that went into the build, you need a git copy of the "
             "repository. Otherwise, use a published release.",),
       steps=("Clone the repository with git, or use a published release.",),
       why=(("Why", "The label tells later which code is running."),))
define("launcher.source.submodule", "A part of the source does not match this copy of the repository",
       state="action",
       lead=("To build Chronicle from source, you need every part at the version that this copy names. {problem}",),
       steps=("Keep any work of your own in those parts first.",
              ("Then, from the top folder of the repository, run:", "git submodule update --init --recursive")),
       why=(("Why", "A build from mixed versions could not be traced to one version of the code."),))
define("launcher.source.local-changes", "The source has changes that are not committed", state="action",
       lead=("To build a source release, you need the build files to match a commit. {problem}",),
       steps=("Commit the changes on a separate branch, or undo the changes.",
              ("Then start Chronicle again:", "chronicle up")),
       why=(("Why", "The build is labelled with the commit, and the label must describe the code exactly."),))
define("launcher.source.no-revision", "Chronicle could not read the commit of this copy", state="action",
       lead=("To label a source build, you need the commit of this copy of the repository.",),
       steps=(("From the top folder of the repository, run this command and fix the error that the command shows:",
               "git rev-parse HEAD"),),
       why=(("Why", "The build is labelled with the commit."),))
define("launcher.source.needs-checkout", "This release has no pre-built images and no source to build them",
       state="action",
       lead=("To start Chronicle, you need a published release, which comes with pre-built images.",),
       steps=("Download and unpack a published Chronicle release.",),
       why=(("Why", "A published release names each image by a fixed digest, so the same code runs every time."),))
define("launcher.source.build-failed", "Chronicle could not build the images from source", state="action",
       lead=("To start Chronicle from source, you need the build to finish. The first build error above names the "
             "cause.",),
       steps=("Fix the first build error above.", ("Then start Chronicle again:", "chronicle up")),
       why=(("Why the first error", "Later errors usually follow from the first one."),))

# --------------------------------------------------------------------------------- lock and owner
define("launcher.unfinished", "Chronicle cannot run this command while an earlier change is unfinished",
       state="action",
       lead=("To run [cmd]chronicle {command}[/], you need to finish or undo the earlier change first. The message "
             "above names the change and the command to use.",),
       steps=("Run the command that the message above names.", DOCTOR),
       why=(("Why Chronicle waits", "Starting another change on top of an unfinished one could leave the study's "
             "data in a mixed state."),))
define("launcher.lock.no-path", "Chronicle could not find the lock file for changes", state="action",
       lead=("To run this command, you need the lock that keeps two Chronicle changes from running at the same "
             "time.",),
       steps=(DOCTOR,),
       why=(("Why a lock", "Two changes at the same time could overwrite each other."),))
define("launcher.lock.settings-changed", "The settings changed while Chronicle waited for the lock", state="action",
       lead=("To install the command, you need to run the command again with the new settings.",),
       steps=("Run the same command again.",),
       why=(("Why", "The folder for Chronicle's state or the installation name changed in the settings file."),))
define("launcher.lock.symlink", "The lock file {file} is a link", state="action",
       lead=("To run this command, you need the lock file to be a real file in [file]{state}[/].",),
       steps=("Ask your IT contact to check why the lock file is a link, and to replace the link with an empty "
              "file.",),
       why=(("Why Chronicle stopped", "Chronicle never follows a link from the lock file, so the lock cannot be "
             "moved somewhere else."),))
define("launcher.lock.unwritable", "Chronicle could not open the lock file {file}", state="action",
       lead=("To run this command, you need your account to be able to write to [file]{state}[/].",),
       steps=("Check that your account owns that folder and that the computer has free space.",
              "Then run the command again."),
       why=(("Why a lock", "The lock keeps two Chronicle changes from running at the same time."),))
define("launcher.lock.busy", "Another Chronicle command is changing this installation", state="action",
       lead=("To run this command, you need the other command to finish first.",),
       steps=(DOCTOR, "Wait until the other command finishes, then run this command again."),
       why=(("Why Chronicle waits", "Two changes at the same time could overwrite each other."),))
define("launcher.not-owner", "This release does not run the study on this computer", state="action",
       form="line",
       lead=("To run [cmd]chronicle {command}[/], use the chronicle command, which always runs the release that "
             "runs the study:",),
       steps=(("", "chronicle {command}"),))

# ----------------------------------------------------------------------------------------- up
define("launcher.up.changed-under-lock", "The settings changed while Chronicle waited for the lock",
       state="action",
       lead=("To start Chronicle, you need to run the command again with the new settings.",),
       steps=(("Start Chronicle again:", "chronicle up"),),
       why=(("Why", "The folder for Chronicle's state or the installation name changed in the settings file."),))
define("launcher.up.cert-failed", "Chronicle could not prepare the certificates", state="action",
       lead=("To start Chronicle, you need valid certificates in [file]{folder}[/]. The error above names the "
             "problem.",),
       steps=("Fix the problem that the error above names.", ("Then start Chronicle again:", "chronicle up")),
       why=(("Why", "Every connection to Chronicle is encrypted with these certificates."),))
define("launcher.up.monitoring-cert-failed", "The monitoring certificates could not be prepared.", state="action",
       form="line",
       lead=("Chronicle starts without the monitoring pages. The error above names the problem.",),
       steps=(DOCTOR,))
define("launcher.up.cert-state", "Chronicle could not check the prepared certificates", state="action",
       lead=("To start Chronicle, you need to read the certificates in [file]{folder}[/].",),
       steps=(DOCTOR,),
       why=(("Why", "Chronicle restarts the services only when a certificate changed."),))
define("launcher.up.starting", "Starting Chronicle", form="heading")
define("launcher.up.first-run", "On the first start Chronicle also prepares the study's data. The window stays "
       "quiet until the services are ready.", form="text")
define("launcher.up.no-services", "Chronicle could not list the services to start", state="action",
       lead=("To start Chronicle, you need the service list of this release. The error above names the problem.",),
       steps=(("To see the full error, run:", "chronicle compose config"),),
       why=(("Why", "Chronicle starts exactly the services that the list names."),))
define("launcher.up.empty", "This release names no services to start", state="action",
       lead=("To start Chronicle, you need a complete release.",),
       steps=("Unpack the release again, or ask your study's Chronicle contact.",),
       why=(("Why", "Chronicle starts exactly the services that the release names."),))
define("launcher.up.failed", "Chronicle did not start", state="action",
       lead=("To start Chronicle, you need to find which service did not become ready.",),
       steps=(("Read the service logs:", "chronicle logs"),
              DOCTOR,
              ("After fixing the problem, start Chronicle again:", "chronicle up")),
       why=(("Why look at the logs", "Each service writes the reason for a failed start to the log."),))
define("launcher.up.record-failed", "Chronicle started, but could not record the certificates in use",
       state="action",
       lead=("To finish the start, you need to be able to write to [file]{folder}[/].",),
       steps=("Check that your account can write to that folder.", ("Then run:", "chronicle up")),
       why=(("If the record stayed missing", "The regular schedule would restart the services every time the "
             "schedule runs."),))
define("launcher.up.ca-failed", "Chronicle could not export the trial certificate authority", state="action",
       lead=("To let test phones connect, you need the trial certificate authority. The error above names the "
             "problem.",),
       steps=("Fix the problem that the error above names.", ("Then start Chronicle again:", "chronicle up")),
       why=(("Why", "Each test phone installs this authority to trust the trial server."),))
define("launcher.up.public-failed", "The public HTTPS address does not answer correctly", state="action",
       lead=("To receive data from the phones, you need the public HTTPS address to reach this server. The failed "
             "check above names the problem.",),
       steps=("Fix the problem that the check above names, often with your IT contact.",
              ("Then start Chronicle again:", "chronicle up")),
       why=(("Why", "The phones upload the study's data through the public address."),))
define("launcher.up.started", "Chronicle is running", state="ok",
       steps=(("Check from outside that only the public parts can be reached:", "chronicle verify"),))
define("launcher.up.resume-failed", "Chronicle started, but could not turn the regular schedule back on",
       state="action",
       lead=("To keep Chronicle checked and restarted after this computer starts, you need the regular schedule.",),
       steps=(DOCTOR,),
       why=(("What the schedule does", "The schedule restarts Chronicle after this computer starts and checks "
             "Chronicle regularly."),))

# ------------------------------------------------------------------------- status, down, logs
define("launcher.status.failed", "Chronicle could not read the state of the services", state="action",
       lead=("To see the services, you need the program that runs Chronicle's services to be working.",),
       steps=(("Check that the program is running:", "docker info"),),
       why=(("Why", "Chronicle asks that program which services are running."),))
define("launcher.doctor.unavailable", "Chronicle could not load the diagnostic checks", state="action",
       lead=("To run the checks, you need the release file [file]{file}[/].",),
       steps=("Check that your account can open the file.",),
       why=(("Why Chronicle stopped", "The diagnostic checks are defined in that release file."),))
define("launcher.down.pause-failed", "Chronicle could not pause the regular schedule before stopping",
       state="action",
       lead=("To stop Chronicle, you need to pause the schedule first, or the schedule would start Chronicle "
             "again.",),
       steps=(DOCTOR,),
       why=(("Why pause first", "The regular schedule starts Chronicle when Chronicle is not running."),))
define("launcher.down.failed", "Chronicle could not stop every service", state="action",
       lead=("To stop Chronicle, you need to fix the error above.",),
       steps=("Fix the error above.", ("Then stop Chronicle again:", "chronicle down")),
       why=(("Why", "A service that is still running keeps receiving data."),))
define("launcher.down.done", "Chronicle is stopped", state="ok",
       lead=("The study's data stays on this computer. The regular schedule is paused.",),
       steps=(("To start Chronicle again:", "chronicle up"),))

# ------------------------------------------------------------------------------- monitoring
define("launcher.monitoring.off", "Monitoring is turned off for this installation", state="action",
       lead=("To use the monitoring pages, you need to turn monitoring on in setup.",),
       steps=(("Run setup and answer yes to the monitoring question:", "chronicle setup"),),
       why=(("Why", "The monitoring pages run only when setup turned monitoring on."),))
define("launcher.monitoring.heading", "Private monitoring: [file]{grafana}[/]", form="heading")
define("launcher.monitoring.reachable", "The monitoring pages answer on the private address.", state="ok",
       form="line")
define("launcher.monitoring.unreachable", "The monitoring pages do not answer at {grafana} on this server",
       state="action",
       lead=("To use the monitoring pages, you need the monitoring service to be running.",),
       steps=(DOCTOR,),
       why=(("Why", "The monitoring pages are a separate service from the rest of Chronicle."),))
define("launcher.monitoring.list-failed", "Chronicle could not list the monitoring services", state="action",
       lead=("To show the monitoring state, you need the service list of this release.",),
       steps=(DOCTOR,),
       why=(("Why", "Chronicle shows exactly the services that the list names."),))
define("launcher.monitoring.viewer-password", "Choose a password for {viewer}", form="question",
       lead=("Use at least 16 characters. What you type is not shown.",))
define("launcher.monitoring.password-prompt", "Viewer password: ", form="text")
define("launcher.monitoring.password-confirm", "Type the viewer password again: ", form="text")
define("launcher.monitoring.password-missing", "Chronicle expected the viewer password on the input",
       state="action",
       lead=("To set the viewer password, you need two matching entries.",),
       steps=("Enter the same password on both lines.",),
       why=(("Why twice", "The second copy confirms the first."),))
define("launcher.monitoring.password-mismatch", "The two viewer passwords are different", state="action",
       lead=("To set the viewer password, you need to type the same password twice.",),
       steps=(("Run the command again:", "chronicle monitoring {action} {viewer}"),),
       why=(("Why twice", "Typing the password twice catches a typing mistake that nobody can see on the "
             "screen."),))
define("launcher.monitoring.password-short", "The viewer password is shorter than 16 characters", state="action",
       lead=("To set the viewer password, you need at least 16 characters.",),
       steps=(("Run the command again:", "chronicle monitoring {action} {viewer}"),),
       why=(("Why 16 characters", "A long password is much harder to guess."),))
define("launcher.monitoring.viewer-name", "The viewer name {viewer} cannot be used", state="action",
       lead=("To manage a viewer, you need a name of 1 to 64 letters, digits, dots, underscores or dashes that "
             "starts with a letter or digit.",),
       steps=(("Run the command again with such a name:", "chronicle monitoring {action} NAME"),),
       why=(("Why", "The monitoring pages accept only these characters in a name."),))
define("launcher.monitoring.admin", "The monitoring administrator cannot be managed as a viewer", state="action",
       lead=("To manage a viewer, you need a name other than admin.",),
       steps=(("Run the command again with another name:", "chronicle monitoring {action} NAME"),),
       why=(("Why", "The administrator account is managed by Chronicle itself."),))
define("launcher.monitoring.viewer-failed", "The viewer change did not finish", state="action",
       lead=("To change the viewer, you need the monitoring pages to accept the change. The error above names the "
             "problem.",),
       steps=(("Read the monitoring log:", "chronicle logs grafana"), "Fix the first error in the log."),
       why=(("Why", "The monitoring pages keep a separate list of viewers."),))
define("launcher.monitoring.viewer-added", "{viewer} can now open the monitoring pages.", state="ok", form="line")
define("launcher.monitoring.viewer-removed", "{viewer} can no longer open the monitoring pages.", state="ok",
       form="line")
define("launcher.monitoring.viewer-reset", "{viewer} has the new password for the monitoring pages.", state="ok",
       form="line")

# ------------------------------------------------------------------------------ python, backup
define("launcher.python-missing", "Chronicle needs python3 on this computer", state="action",
       lead=("To run this command, you need python3, version 3.9 or newer.",),
       steps=("Install python3 with the package tool of this computer, for example apt, dnf or brew.",),
       why=(("Why", "Chronicle's commands are written partly in Python."),))
define("launcher.python-old", "Chronicle needs python3 version 3.9 or newer", state="action",
       lead=("To run this command, you need a newer python3 than this computer has.",),
       steps=("Install python3 version 3.9 or newer with the package tool of this computer.",),
       why=(("Why", "Chronicle's commands use features of Python 3.9."),))
define("launcher.backup.no-overlay", "Backups are not set up for this installation", state="action",
       lead=("To make a backup, you need backups turned on in setup.",),
       steps=(("Run setup again:", "chronicle setup"),),
       why=(("Why", "Setup chooses where the backups go and how long the backups are kept."),))
define("launcher.backup.failed", "The backup did not finish", state="action",
       lead=("To make a backup, you need the backup service to finish without an error.",),
       steps=(("Read the backup log:", "chronicle logs db-backup"), DOCTOR),
       why=(("If no backup finished", "The newest backup would stay the one from before this command."),))
define("launcher.backup.done", "The backup is made and checked", state="ok",
       lead=("The backup is in [file]{folder}[/].",))

# ---------------------------------------------------------------------- reconcile, deletion
define("launcher.reconcile.failed", "Chronicle could not change the regular schedule", state="action",
       lead=("To change the schedule, you need the schedule tool of this computer to work. The message above "
             "names the problem.",),
       steps=(DOCTOR,),
       why=(("What the schedule does", "The schedule restarts Chronicle after this computer starts and checks "
             "Chronicle regularly."),))
define("launcher.reconcile.stopped", "The regular schedule is paused.", state="ok", form="line",
       steps=(("To turn the schedule back on, start Chronicle:", "chronicle up"),))
define("launcher.reconcile.removed", "The regular schedule is removed from this computer.", state="ok",
       form="line")
define("launcher.deletion.bad-study", "The study identifier is not valid", state="action",
       lead=("To show a deletion, you need the identifier as shown in the dashboard, for example "
             "6f1c2a9e-1d2b-4c3d-8e9f-0a1b2c3d4e5f.",),
       steps=(("Run the command again with that identifier:", "chronicle deletion-status STUDY_ID"),),
       why=(("Why", "Chronicle reads only an exact identifier."),))
define("launcher.deletion.bad-operation", "The deletion identifier is not valid", state="action",
       lead=("To show one deletion, you need the deletion identifier as the dashboard shows the identifier.",),
       steps=(("Run the command again:", "chronicle deletion-status STUDY_ID DELETION_ID"),),
       why=(("Why", "Chronicle reads only an exact identifier."),))
define("launcher.deletion.failed", "Chronicle could not read the deletion records", state="action",
       lead=("To show a deletion, you need the study's data service to be running.",),
       steps=(("Check the services:", "chronicle status"), DOCTOR),
       why=(("Why", "These records are stored together with the study's data."),))

# -------------------------------------------------------------------------- update, rotation
define("launcher.update.tool-missing", "Updates need the program {tool}", state="action",
       lead=("To update Chronicle, you need {tool} on this computer.",),
       steps=("Install {tool} with the package tool of this computer, for example apt, dnf or brew.",
              ("Then run the update again:", "chronicle update")),
       why=(("Why", "The update downloads and checks the new release with {tool}."),))
define("launcher.front-door-edited", "A settings file that this installation no longer reads was changed",
       state="action", form="line",
       lead=("[file]{edited}[/] changed after the last update, but this installation reads [file]{active}[/].",),
       steps=("Make the same change in [file]{active}[/]. The older file is kept only to go back to the earlier "
              "release.",))
