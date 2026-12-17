"""Messages shared by every command."""
from . import define, COPY, SEND_IT

# The screen for an error no specific message covers: the plain explanation, then the error's own
# text on the Details line (rule 10).
define(
    "general.stopped", "Chronicle could not finish this command", state="action",
    lead=("To run the command again, you need to fix the cause of the problem first. The Details line at the end names the problem.",),
    steps=(
        ("Run this command. The command checks this computer and lists anything to fix:", "chronicle doctor"),
        "Fix each item that the check marks with ✖ or ▲. Then run the first command again.",
        "If the check finds nothing to fix, copy this screen, including the Details line. " + COPY,
        SEND_IT,
    ),
    why=(
        ("What the Details line is", "The Details line describes the problem in technical terms. Your IT contact "
         "can use the Details line to find the cause."),
        ("Before you try again", "If the same problem is still there, the command would stop again at the same "
         "place."),
    ),
)

define(
    "general.interrupted", "The command was stopped before the command finished", state="action",
    lead=("Before you run the command again, you need to check the state of this computer.",),
    steps=(("Run this command:", "chronicle doctor"),
           "Fix each item that the check marks with ✖ or ▲. Then run the first command again."),
    why=(("Why check first", "A command that was stopped can leave a change half made. The check shows any "
          "half-made change and the command that finishes or undoes the change."),),
)

define(
    "general.usage", "This command was typed in a form Chronicle does not accept", state="action",
    lead=("To run this command, you need to type the command in the form below.",),
    steps=(("Type the command again, in this form:", "{usage}"),),
    why=(("Why Chronicle stopped", "Chronicle does nothing with a command that Chronicle cannot read exactly, so a "
          "typing mistake cannot change this computer."),),
)

define(
    "general.unknown-command", "Chronicle has no command named {command}", state="action",
    lead=("To go on, you need one of the commands in the list that the command below shows.",),
    steps=(("Show the list of commands:", "chronicle help"),),
    why=(("Why Chronicle stopped", "Chronicle does nothing with a command that Chronicle does not know, so a typing "
          "mistake cannot change this computer."),),
)

# Fallbacks for a warning or note whose text has no message of its own: the text is the detail.
define("general.warning", "Chronicle found something you need to check", state="action", form="line",
       lead=("The Details line below names what to check.",))
define("general.note", "Chronicle has a note for you", form="line",
       lead=("The Details line below has the note.",))
