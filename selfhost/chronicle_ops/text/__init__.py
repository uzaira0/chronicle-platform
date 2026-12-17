"""Every operator message of the self-host command line, by id.

One module per area. A message is defined once here and shown by chronicle_ops.ui, in Rich on a
colour terminal and as plain text otherwise. Writing rules (the user's, 9 Dec 2026):

1. Say first, positively, what the person needs to do. A consequence that has not happened is a
   condition ("If ..., the study would ..."), never a fact; nothing reads as a threat.
2. "Why this matters" is headed bullets.
3. Name a file or folder with its full folder path ([file]...[/]).
4. Colour carries meaning: [cmd] commands, [file] files and folders, [key] keys, [secret] secrets,
   [code] codes and setting names, [warn] warnings.
5. Commands are written `chronicle ...`, on their own line, never wrapped.
6. Ask only for what the person can do from where they are.
7. Report only what the server can observe.
8. Copy is ⌘C on a Mac and right-click on Windows; never Ctrl+C.
9. No "step N" for a stage inside a numbered list; no pronoun whose antecedent a translator must
   guess (name the thing again).
10. Plain words; technical detail goes on the separate Details line (the `detail` field).
"""
import os

from ..ui import Message

MESSAGES = {}


def translated(english, spanish):
    language = os.environ.get('LC_ALL') or os.environ.get('LC_MESSAGES') or os.environ.get('LANG', '')
    return spanish if language.lower().startswith('es') else english


def define(message_id, title, **fields):
    if message_id in MESSAGES:
        raise ValueError(f"operator message {message_id} is defined twice")
    MESSAGES[message_id] = Message(message_id, title, **fields)
    return MESSAGES[message_id]


# Shared wording, so every message says these the same way.
COPY = ("Select the lines with the mouse, then copy the lines: [key]⌘C[/] on a Mac, [key]right-click[/] on "
        "Windows. [warn]Do not press Ctrl+C[/]: Ctrl+C stops the program.")
SEND_IT = "Send the copied lines to your IT contact."

from . import general  # noqa: E402,F401
from . import launcher  # noqa: E402,F401
from . import doctor  # noqa: E402,F401
from . import verify  # noqa: E402,F401
from . import update  # noqa: E402,F401
from . import restore  # noqa: E402,F401
from . import rotate  # noqa: E402,F401
from . import host  # noqa: E402,F401
from . import backup_setup  # noqa: E402,F401
