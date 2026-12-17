"""Every operator message passes the operator text checker (operator_text_rules.py, the user's rules of 9 Dec 2026).

Messages of the Python catalog (chronicle_ops.text) are rendered as plain text with sample values; the
messages that container scripts print from bash (they run where chronicle_ops is not installed) are
read from their status rows and screen templates. Each becomes one checker block with the metadata the checker
reads: the badge, the kind (normal for a screen that reports a problem or asks for a decision, status for
ALL GOOD, choice for a question, line for one row of a check list, text otherwise) and the calm flag.

    python3 tests/selfhost-py/test_operator_text.py --print   writes the blocks to stdout
"""
import re
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "selfhost"))
sys.path.insert(0, str(HERE))

import operator_text_rules as rules  # noqa: E402
from operator_screens import sample_fields  # noqa: E402
from chronicle_ops import ui  # noqa: E402
from chronicle_ops.text import MESSAGES  # noqa: E402

# Bash scripts that run inside a container, or before Python is known to exist, and print operator
# lines themselves in the same plain style (selfhost/guard-config.sh and the others).
CONTAINER_SCRIPTS = ("guard-config.sh", "verify-config.sh", "secrets-init.sh", "restore.sh", "cert-init.sh",
                     "ca-export.sh", "network-policy.sh")
BASH_CALL = re.compile(
    r'^\s*(?:[^#\n]*?(?:\|\||&&|\bthen\b|\belse\b|[;){])\s*)?(?:[A-Z_]+=\S*\s+)?'
    r'(ok|bad|fail|warn|note|advise|command_line)\s+"((?:[^"\\]|\\.)*)"', re.M,
)
BASH_SCREEN = re.compile(r"<<'?(OPERATOR_SCREEN|OPERATOR_TRIAL)'?\n(.*?)\n\1$", re.M | re.S)


def kind(message):
    if message.form == "question":
        return "choice"
    if message.form != "screen":
        return message.form
    if message.state in ("action", "alarm"):
        return "normal"
    return "status" if message.state == "ok" else "text"


def catalog_blocks():
    for message in MESSAGES.values():
        fields = sample_fields(message)
        fields.pop("detail", None)  # the technical Details line is not prose (rule 10)
        text = ui.render_plain(message, fields).strip("\n")
        badge = message.state if message.form == "screen" and message.state else "none"
        yield message.id, badge, kind(message), message.calm, text


def container_blocks():
    for name in CONTAINER_SCRIPTS:
        path = ROOT / "selfhost" / name
        if not path.is_file():
            continue
        source = path.read_text()
        for match in BASH_CALL.finditer(source):
            function, text = match.groups()
            line = source.count("\n", 0, match.start()) + 1
            text = re.sub(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)[^}\s]*\}?", r"<\1>", text.replace('\\"', '"'))
            symbol = {"ok": "✔", "bad": "✖", "fail": "✖", "warn": "▲", "note": "•", "advise": "•"}
            body = "       " + text if function == "command_line" else f"  {symbol[function]} {text}"
            yield f"selfhost/{name}:{line}", "none", "line", False, body
        for match in BASH_SCREEN.finditer(source):
            screen, body = match.groups()
            line = source.count("\n", 0, match.start()) + 1
            if screen == "OPERATOR_SCREEN":
                yield f"selfhost/{name}:{line}", "action", "normal", False, "▲  ACTION NEEDED\n" + body
            else:
                trial = body.strip().replace("${URL}", "http://192.168.1.50/local-ca.crt")
                yield f"selfhost/{name}:{line}", "none", "normal", False, trial


def blocks():
    yield from catalog_blocks()
    yield from container_blocks()


def as_markdown(items):
    out = []
    for name, badge, block_kind, calm, text in items:
        badge_line = {"ok": "✔  ALL GOOD", "action": "▲  ACTION NEEDED", "alarm": "✖  ALARM — ACT NOW"}
        body = text if badge == "none" else text  # the plain render already starts with the badge line
        out.append(f"## {name}\n\n<!-- badge: {badge}; kind: {block_kind}; calm: {'yes' if calm else 'no'} -->\n"
                   f"```\n{body}\n```\n")
        assert badge == "none" or body.startswith(badge_line[badge])
    return "\n".join(out)


# Messages that show the participants' public HTTPS address (the address the phones use) or an example of
# one. The checker's address rule is about the dashboard, which is never shown at a public address
# (ADDENDUM 12 of the 9 Dec design); these messages name no dashboard address.
PUBLIC_ADDRESS_MESSAGES = {"launcher.setup.enrollment", "launcher.setup.origin-invalid"}
PUBLIC_ADDRESS_FINDING = "address not on the operator's computer or the internal listener"


class OperatorTextTests(unittest.TestCase):
    def test_every_message_passes_the_operator_text_checker(self):
        failures = []
        for name, badge, block_kind, calm, text in blocks():
            for finding in rules.check(name, badge, block_kind, calm, text):
                if name in PUBLIC_ADDRESS_MESSAGES and finding.startswith(PUBLIC_ADDRESS_FINDING):
                    continue
                failures.append(f"{name}: {finding}")
        self.assertEqual([], failures, "\n".join(failures))

    def test_the_checker_reads_every_block(self):
        items = list(blocks())
        parsed = list(rules.blocks(as_markdown(items)))
        self.assertEqual(len(items), len(parsed))
        self.assertGreater(len(items), 0)


if __name__ == "__main__":
    if "--print" in sys.argv:
        print(as_markdown(blocks()))
    else:
        unittest.main()
