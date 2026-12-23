"""Backup password screens and doctor rows."""
from . import COPY, define, translated

define("passwords.start", translated("1. Save two backup passwords", "1. Guarda dos contraseñas de respaldo"), form="text", lead=(
    translated("Either password lets you read the backups. Save each file in more than one safe place away "
               "from this server. Keep the two files apart. Anyone with either password can read the study backups.",
               "Cada contraseña permite leer las copias de seguridad del estudio. Guarda cada archivo en más de "
               "un lugar seguro fuera del servidor. Mantén los dos archivos separados."),
    translated("Use a private window without recording or screen sharing. " + COPY,
               "Usa una ventana privada sin grabar ni compartir la pantalla. Selecciona el texto con el ratón. "
               "Copia con ⌘C en Mac o con el botón derecho en Windows. No pulses Ctrl+C."),
    translated("Press [key]Enter[/] to see the first file or [key]Q[/] to leave.",
               "Pulsa [key]Enter[/] para ver el primer archivo o [key]Q[/] para salir."),
))
define("passwords.replace-start", translated("1. Save the new backup password 1", "1. Guarda la nueva contraseña de respaldo 1"), form="text", lead=(
    translated("Save the new file in more than one safe place away from this server. Keep the original files. "
               "Password 2 stays the same. Test the new password after recovery finishes.",
               "Guarda el archivo nuevo en más de un lugar seguro fuera del servidor. Conserva los archivos originales. "
               "La contraseña 2 sigue igual. Prueba la contraseña nueva al terminar la recuperación."),
    translated("Use a private window without recording or screen sharing. " + COPY,
               "Usa una ventana privada sin grabar ni compartir la pantalla. Selecciona el texto con el ratón. "
               "Copia con ⌘C en Mac o con el botón derecho en Windows. No pulses Ctrl+C."),
    translated("Press [key]Enter[/] to see the new file or [key]Q[/] to leave.",
               "Pulsa [key]Enter[/] para ver el archivo nuevo o [key]Q[/] para salir."),
))
define("passwords.file", translated("{number}. Backup password {index} of 2 · check code [code]{code}[/]",
                                    "{number}. Contraseña {index} de 2 · código [code]{code}[/]"), form="text", lead=(
    translated("Copy the following lines to a new text file named [file]{filename}[/].",
               "Copia estas líneas en un archivo de texto nuevo llamado [file]{filename}[/]."),
    translated("[secret]{password}[/]\nServer  {server}\nBackup password {index}  ({code})\nCreated  {date}\nBackups at  {location}",
               "[secret]{password}[/]\nServidor  {server}\nContraseña {index}  ({code})\nFecha  {date}\nCopias en  {location}"),
    translated("To test recovery, run this command on the server and enter the password above. "
               "The test restores a temporary copy and leaves the study unchanged.",
               "Para probar la recuperación, ejecuta este comando en el servidor e introduce la contraseña. "
               "La prueba restaura una copia temporal sin modificar el estudio."),
    "[cmd]chronicle passwords check {index}[/]",
    translated("[key]S[/] Saved   [key]B[/] Back   [key]Q[/] Cancel",
               "[key]S[/] Guardado   [key]B[/] Volver   [key]Q[/] Cancelar"),
))
define("passwords.confirm", translated("4. Did you save both files?", "4. ¿Guardaste los dos archivos?"), form="text", lead=(
    "[file]{first}[/]\n[file]{second}[/]",
    translated("Press [key]1[/] or [key]2[/] to see a file again. Press [key]B[/] to go back or [key]Q[/] to cancel.",
               "Pulsa [key]1[/] o [key]2[/] para ver un archivo de nuevo. [key]B[/] para volver o [key]Q[/] para cancelar."),
    translated("Press [key]Y[/] to register both passwords. The server keeps password 1. The server cannot show password 2 again.",
               "Pulsa [key]Y[/] para registrar ambas contraseñas. El servidor conserva la primera. No volverá a mostrar la segunda."),
))
define("passwords.resume", translated("To resume setup, enter both passwords from the files you saved.",
                                     "Para continuar, introduce las contraseñas de los dos archivos guardados."), form="text")
define("passwords.done", translated("Chronicle tested both passwords at the backup location.",
                                    "Chronicle probó ambas contraseñas en el destino de las copias."), form="text", lead=(
    translated("Run the following command to start the backup service. After the first scheduled backup, "
               "test each saved copy separately. Enter the password from the file when asked.",
               "Ejecuta el primer comando para iniciar el servicio. Después de la primera copia programada, "
               "prueba cada contraseña por separado. Introduce la contraseña del archivo cuando se solicite."),
    "[cmd]chronicle up[/]", "[cmd]chronicle passwords check 1[/]", "[cmd]chronicle passwords check 2[/]",
))
define("passwords.prompt", translated("Enter backup password {index} ({code}) from the saved file. ",
                                      "Introduce la contraseña {index} ({code}) del archivo guardado. "), form="question")
define("passwords.recovery-location", translated("Checking backup password 1 at location {number}.",
                                                "Verificando la contraseña de copia 1 en el destino {number}."), form="line")
define("passwords.recovered", translated("Chronicle verified the server copies of backup password 1 and the registered keys.",
                                         "Chronicle verificó las copias de la contraseña 1 en el servidor y las claves registradas."),
       form="line", steps=(("", "chronicle doctor"),))
define("passwords.verified", translated("The copy of backup password {index} ({code}) restored the selected backup in a test.",
                                        "La contraseña {index} ({code}) restauró la copia de seguridad en una prueba."),
       form="text", lead=(translated("Backup identifier  [code]{manifest}[/]", "Identificador de la copia  [code]{manifest}[/]"),))
define("passwords.consent-matched", translated(
    "Consent and withdrawals matched the independent record and the running study at the time of this test.",
    "Los consentimientos y retiros coincidieron con el registro independiente y el estudio en curso al realizar esta prueba."), form="text")
define("passwords.consent-unconfirmed", translated(
    "Verify consent and withdrawals before using this backup for recovery. This test could not confirm them.",
    "Verifica los consentimientos y retiros antes de recuperar los datos de esta copia. La prueba no pudo confirmarlos."),
    form="text")
define("passwords.status", translated(
    "Location {number}. The backup service opened the repository with password 1 ({first}). "
    "The entry for password 2 ({second}) is {registration}. "
    "{change}Chronicle cannot see your saved copies or where you keep them.",
    "Destino {number}. El servicio de copias de seguridad abrió el repositorio con la contraseña 1 ({first}). "
    "La entrada de la contraseña 2 ({second}) está {registration}. "
    "{change}Chronicle no puede ver los archivos guardados ni dónde están."), form="text")
define("passwords.changed", translated("The entries differ from setup. Ask your administrator to check access. ",
                                       "Las entradas cambiaron desde la configuración. Pide al administrador que revise el acceso. "),
       form="text")
define("doctor.dump.found", translated("Restrict access to backup location {number}. A copy of the study data there may be unencrypted.",
                                       "Restringe el acceso al destino {number}. Puede haber una copia de la base de datos sin cifrar."),
       form="line")
define("doctor.dump.safety", translated("Keep backup location {number} private. The update saved an unencrypted recovery copy there.",
                                        "Restringe el acceso al destino {number}. La actualización guardó allí una copia de recuperación sin cifrar."),
       form="line")
define("doctor.dump.unread", translated("Check that backup location {number} is connected and readable. Chronicle could not check for unencrypted copies.",
                                        "Revisa el montaje y los permisos del destino {number}. Chronicle no pudo comprobar si hay copias sin cifrar."),
       form="line")
define("doctor.backup-disk", "{summary}", form="line", steps=(("", "chronicle storage"),))
define("doctor.passwords.server", "{summary}", form="line", steps=(
    (translated("If you use sudo, renew your session in this terminal. Otherwise, ask an administrator to check access.",
                "Si usas sudo, renueva la sesión en esta terminal. Si no, pídele a un administrador que revise el acceso."),
     "sudo -v"),
    (translated("Keep the password files private. Repeat the check from the same account.",
                "Mantén privados los archivos de contraseñas. Repite la revisión desde la misma cuenta."),
     "chronicle doctor")))
define("doctor.passwords", "{summary}", form="line", steps=(
    (translated("Test each saved copy separately.", "Prueba cada copia por separado."), "chronicle passwords check 1"),
    (translated("Test the other copy.", "Prueba la otra copia."), "chronicle passwords check 2")))
RECOVERY_WAIT = translated("Resolve the recovery alarm before restarting.",
                           "Resuelve la alarma de recuperación antes de reiniciar.")
PRESERVE_PASSWORDS = translated(
    "Keep all password files. Ask an administrator to check the disks, file permissions and registered backup entries.",
    "Conserva todos los archivos de contraseñas. Pide a un administrador que revise los discos, los permisos y las entradas registradas de las copias.")
define("doctor.passwords.keys-changed", translated(
    "The password entries at location {number} differ from setup.",
    "Las entradas de contraseña del destino {number} difieren de las registradas al configurar las copias."), form="line")
define("doctor.passwords.conflict", "{summary}", form="line", steps=(
    PRESERVE_PASSWORDS,
    translated("The restore command only fills missing files. See docs/BACKUP-RESTORE.md.",
               "El comando de recuperación solo repone archivos que faltan. Consulta docs/BACKUP-RESTORE.md.")))
define("doctor.passwords.restore", "{summary}", form="line", steps=(
    translated("Connect the original disks and every backup location.",
               "Conecta los discos originales y todos los destinos de las copias de seguridad."),
    (translated("In a private terminal, enter the original password only when prompted.",
                "En una terminal privada, escribe la contraseña original solo cuando Chronicle la solicite."),
     "chronicle passwords restore 1")))
define("doctor.passwords.unread", translated("Chronicle could not check the backup passwords at location {number}.",
                                            "Chronicle no pudo comprobar las contraseñas en el destino {number}."), form="line",
       steps=((translated("Check the backup service and the backup location.", "Revisa el servicio y el destino de las copias."),
               "chronicle logs db-backup"),))
define("doctor.passwords.pending", translated("Finish saving the backup passwords.", "Termina de guardar las contraseñas."),
       form="line", steps=(("", "chronicle passwords setup"),))
define("verify.footprint.restic", translated("Encrypted backups have {free} free. Keep {reserve} in reserve.",
                                             "Las copias cifradas tienen {free} libres. Mantén {reserve} de reserva."), form="line")
define("doctor.restic.space", "{space}", form="line")
define("verify.restic.key-checked", translated("The encrypted copy at location {number} matches the current encryption key.",
                                               "La copia cifrada del destino {number} coincide con la clave de cifrado actual."), form="line")
define("verify.restic.key-mismatch", translated("Location {number} has no matching copy of the current encryption key.",
                                                "El destino {number} no tiene una copia de la clave de cifrado actual."), form="line",
       steps=(translated("Keep the current encryption key and check the backup destination.",
                         "Conserva la clave de cifrado actual y revisa el destino de la copia de seguridad."),))
define("verify.restic.key-unchecked", translated("Chronicle could not confirm a copy of the current encryption key at location {number}.",
                                                 "Chronicle no pudo comprobar la copia de la clave actual en el destino {number}."), form="line",
       steps=((translated("Check the backup service and retry after the current backup finishes.",
                          "Comprueba el servicio y vuelve a intentarlo cuando termine la copia."), "chronicle logs db-backup"),))
define("passwords.testing", translated("Testing location {number}", "Probando el destino {number}"), form="text")
define("doctor.restic.copy-checked", translated("A recent backup at location 2 passed the restore test.",
                                               "Una copia reciente del destino 2 superó la prueba de restauración."), form="line")
define("doctor.restic.copy-unchecked", translated("Chronicle could not confirm a recent backup at location 2.",
                                                 "Chronicle no pudo confirmar una copia reciente en el destino 2."), form="line",
       steps=((translated("Check the second backup location.", "Revisa el segundo destino."), "chronicle logs db-backup"),))
