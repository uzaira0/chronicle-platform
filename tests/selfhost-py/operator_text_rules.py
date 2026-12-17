"""The operator text checker the user's design review uses (canonical checkout,
.work/schema-review-20261208/proposal-work/check_operator_text.py, 9 Dec 2026), copied so the suite can run it.

Changes from that file, and only these:
1. the script's module-level main() call runs only when the file is run as a script, and SRC defaults to
   argv[1] alone, so test_operator_text.py can import check();
2. CMDLINE also accepts any line indented exactly seven spaces: chronicle_ops.ui writes every command there
   (the original's own comment: "commands and code-like lines (seven-space indent) are not prose"), and
   this command line also names commands that do not start with chronicle, ssh or https;
3. the banned-word scan skips those command lines too (a command such as `docker info` or `chmod 600 FILE`
   is typed exactly as shown; rule 11 asks for plain words in the sentences around the command).
"""
# MEASURE-QUEUE item 113, text half (9 Dec). Read-only: reads proposal-work/operator-text-20261209.md (written by
# patch_b24q_operator_text.py) and prints one line per failure and a summary line first. Separate from the writer
# (Sol M7): a failure is reported, it does not stop the texts being written. Each block carries a metadata comment:
#   <!-- badge: ok|action|alarm|none; kind: normal|choice|continue|password|status; calm: yes|no -->
# kind normal = reports a problem or asks for a confirmation (needs a positive opening, What to do now, Why);
# choice / continue / password = a setup screen that moves on by a key press or by itself (needs neither);
# status = an ALL GOOD report.
import pathlib, re, sys
SRC = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else None
CALM = "Nothing has been lost. The study's data on this computer is not affected."
BADGES = {"✔  ALL GOOD": "ok", "▲  ACTION NEEDED": "action", "✖  ALARM — ACT NOW": "alarm"}
BANNED_WORDS = ["Docker", "container", "volume", "PostgreSQL", "database", "partition", "filesystem", "file system",
                "mount", "restic", "pg_tde", "keyring", "WAL", "SQL", "uid", "chmod", "USB", "stick",
                "password manager", "cloud", "drive", "disk", "directory", "path", "permission", "kit",
                "emergency kit", "key slot", "slot", "print", "printed", "sheet", "paper"]
BANNED_PHRASES = ["permanently lost", "every participant", "has made a backup", "nobody can open", "nobody could open",
                  "Chronicle team cannot", "cannot open them", "close the window", "close this window",
                  "Chronicle did not make this change"]
CASE_SENSITIVE = {"WAL", "SQL", "USB"}
PRONOUNS = re.compile(r"\b(it|its|they|them|their|It|Its|They|Them|Their)\b")
IDIOMS = ["as long as", "brought back", "bring back", "brings back", "come back", "gone", "for good", "go ahead",
          "let go", "run short", "on purpose", "at once", "by hand", "in the meantime"]
LOSS = re.compile(r"\b(lost|lose|loses|losing|loss|delete|deletes|deleted|deletion|damage|damaged|erase|erased|"
                  r"erasure|destroy|destroys|destroyed|corrupt|corrupted)\b", re.I)
IMPERATIVE = re.compile(r"^(Then\s+|After that,\s+)?([Dd]elete|[Rr]emove|[Ee]rase|[Ss]ave|[Kk]eep|[Cc]heck|[Mm]ake)\b")
LOCAL_HOST = re.compile(r"^(127\.0\.0\.1|localhost|<INTERNAL_BIND>|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|"
                        r"172\.(1[6-9]|2\d|3[01])\.\d+\.\d+)(:\d+|:<[A-Za-z_ ]+>)?(/|$)")
SEND_TO_DASHBOARD = re.compile(r"(In the dashboard,|in the dashboard, go to|go to Settings ›|open the dashboard|"
                               r"Open the dashboard)")
CMDLINE = re.compile(r"^(\s{5,}(chronicle |ssh |https://|move$|<)| {7}\S)")  # a command, address or typed value on its own line
STEP = re.compile(r"^\s{2}(\d+)\.\s")
COMMAND_INLINE = re.compile(r"^\s{2}\d+\.\s.*\b(chronicle|ssh) [a-z-]{2,}")

def blocks(text):
    pat = re.compile(r"^## ([^\n]+)\n\n<!-- badge: (\w+); kind: (\w+); calm: (\w+) -->\n```\n(.*?)\n```", re.S | re.M)
    for m in pat.finditer(text):
        yield m.group(1), m.group(2), m.group(3), m.group(4) == "yes", m.group(5)

UNIT_START = re.compile(r"^(\s{2}\d+\.\s|\s{2}-\s|\s{2}•\s|\s{2}\[|What to do now:|Why this matters:|\S)")

def units(prose_lines):
    """Steps, bullets and paragraphs, each with its prefix ("3.", "- Heading:") removed; a continuation line
    (indented more than its unit's first line) joins the unit before it."""
    out, cur = [], None
    for l in prose_lines:
        if not l.strip(): cur = None; continue
        if cur is not None and re.match(r"^\s{4,}\S", l) and not re.match(r"^\s{2}\d+\.\s", l):
            out[-1][1].append(l.strip()); continue
        kind = "step" if re.match(r"^\s{2}\d+\.\s", l) else "bullet" if re.match(r"^\s{2}-\s", l) else "line"
        if (kind == "line" and cur is not None and out and out[-1][0] == "line" and not out[-1][1][-1].endswith(":")
                and l.strip() not in ("What to do now:", "Why this matters:")):
            out[-1][1].append(l.strip()); continue
        t = re.sub(r"^\s*(\d+\.|-\s+[^:]+:|•)\s*", "", l.strip()) if kind != "line" else l.strip()
        out.append((kind, [t])); cur = True
    return [(k, " ".join(ts)) for k, ts in out]

def sentences(prose):
    if isinstance(prose, str): prose = [("line", re.sub(r"\s+", " ", prose))]
    res = []
    for _, u in prose:
        res += [x.strip() for x in re.split(r"(?<=[.!?])\s+(?=[A-Z\"])", u) if x.strip()]
    return res

def check(name, badge, kind, calm, body):
    f = []
    lines = body.split("\n")
    if lines and lines[0] in BADGES:
        if BADGES[lines[0]] != badge: f.append(f"badge line {lines[0]!r} differs from metadata {badge}")
        lines = lines[1:]
    elif badge != "none":
        f.append("metadata names a badge but the block has no badge line")
    if lines and re.match(r"^[✔▲✖]", lines[0]): f.append(f"unknown badge {lines[0]!r}")
    title, rest = (lines[0], lines[1:]) if lines else ("", [])
    text = "\n".join(lines)
    # commands and code-like lines (seven-space indent) are not prose
    prose_lines = [l for l in rest if not CMDLINE.match(l) and not re.match(r"^-{5} ", l)]
    prose = units(prose_lines)
    low = text.lower()
    words = "\n".join(l for l in lines if not re.match(r"^ {7}\S", l))  # change 3: a command is not prose
    for w in BANNED_WORDS:
        flags = 0 if w in CASE_SENSITIVE else re.I
        for m in re.finditer(r"(?<![\w/.-])" + re.escape(w) + r"(?![\w-])", words, flags):
            f.append(f"banned word {w!r}: …{words[max(0, m.start()-40):m.end()+30].replace(chr(10), ' ')}…")
    for ph in BANNED_PHRASES:
        if ph.lower() in low: f.append(f"banned phrase {ph!r}")
    for i, l in enumerate(text.split("\n")):
        if "./chronicle" in l: f.append(f"`./chronicle` (only the README's first-run setup line may use it): {l.strip()}")
        if re.search(r"✔\s*(opens|accepted)", l) or re.search(r"\baccepted\b", l): f.append(f"'opens'/'accepted' as a password result: {l.strip()}")
        if kind == "status" or name.startswith("Backup passwords: Doctor"):
            if "✔" in l and re.search(r"password", l, re.I): f.append(f"✔ on a line that names a password: {l.strip()}")
    for s in sentences(prose):
        if "Ctrl+C" in s and not re.search(r"\bnot\b", s): f.append(f"Ctrl+C outside a 'do not' sentence: {s}")
    if name.startswith("Backup passwords: Setup"):
        for l in rest:
            if STEP.match(l) and "chronicle passwords" in l: f.append(f"setup step asks for `chronicle passwords`: {l.strip()}")
    # translation
    for s in sentences(prose):
        for m in PRONOUNS.finditer(s): f.append(f"pronoun {m.group(1)!r}: {s}")
        for idm in IDIOMS:
            if re.search(r"\b" + re.escape(idm) + r"\b", s, re.I): f.append(f"idiom {idm!r}: {s}")
        if re.search(r"second password", s, re.I) and not re.search(r"backup", s, re.I): f.append(f"'second password' without 'backup': {s}")
    # addresses
    for m in re.finditer(r"https://(\S+)", text):
        if not LOCAL_HOST.match(m.group(1)): f.append(f"address not on the operator's computer or the internal listener: https://{m.group(1)}")
    # dashboard rule: a block that sends the operator to the dashboard carries the tunnel command and the address
    if any(k == "step" and SEND_TO_DASHBOARD.search(u) for k, u in prose):
        ssh = re.search(r"ssh -N[^\n]*", text)
        addr = re.search(r"https://(127\.0\.0\.1|<INTERNAL_BIND>)[^\s]*/chronicle", text)
        if not ssh: f.append("sends the operator to the dashboard without the tunnel command")
        elif "-o ExitOnForwardFailure=yes" not in ssh.group(0) or not re.search(r"-L 127\.0\.0\.1:", ssh.group(0)):
            f.append(f"tunnel command lacks -o ExitOnForwardFailure=yes or the 127.0.0.1 local bind: {ssh.group(0)}")
        if not addr: f.append("sends the operator to the dashboard without the address")
    # Why this matters: headed bullets
    if "Why this matters:" in text:
        after = text.split("Why this matters:", 1)[1].split("\n")[1:]
        if not after or not re.match(r"^  - [^:]+: \S", after[0]): f.append("'Why this matters:' does not start with a headed bullet")
        for l in after:
            if l and not (re.match(r"^  - [^:]+: \S", l) or l.startswith("    ")):
                f.append(f"line under 'Why this matters:' is neither a headed bullet nor a continuation: {l!r}"); break
    # loss sentences
    loss_units = units([re.sub(r"\"[^\"]*\"", "\"\"", l) for l in prose_lines if not re.search(r"\S {3,}\S", l)])
    for s in sentences(loss_units):
        if not LOSS.search(s) or s in CALM: continue
        if re.match(r"^(If|Only if|While|Until|Before|Do not)\b", s) or re.search(r"\b(would|could|might)\b", s): continue
        if IMPERATIVE.match(s) or re.match(r"^To \w+.*, you need\b", s): continue
        f.append(f"loss sentence is not a condition: {s}")
    # the calm line
    first = rest[0] if rest else ""
    if calm and first != CALM: f.append("marked as reporting a problem, but the first line after the title is not the calm line")
    if not calm and CALM in text: f.append("carries the calm line but is not marked as reporting a problem")
    if badge == "ok" and CALM in text: f.append("ALL GOOD carries the calm line")
    # structure
    if kind == "normal":
        if not re.search(r"(you need|you will use|can restore|can open)", text): f.append("no positive opening")
        if "What to do now:" not in text: f.append("no 'What to do now:'")
        if "Why this matters:" not in text: f.append("no 'Why this matters:'")
        nums = [int(STEP.match(l).group(1)) for l in text.split("What to do now:", 1)[-1].split("Why this matters:")[0].split("\n") if STEP.match(l)]
        if nums != list(range(1, len(nums) + 1)) or not nums: f.append(f"steps are not numbered 1 to n: {nums}")
    for l in text.split("\n"):
        if COMMAND_INLINE.match(l): f.append(f"command on the same line as the step's words: {l.strip()}")
    shows = any(CMDLINE.match(l) for l in text.split("\n")) or "BEGIN CHRONICLE BACKUP PASSWORD" in text
    tl = text.split("\n")
    # a blank line between numbered steps and between key choices
    for i in range(1, len(tl)):
        if re.match(r"^  (\d+\.|\[[A-Z0-9]\])\s", tl[i]) and tl[i - 1].startswith("  ") and tl[i - 1].strip():
            f.append(f"no blank line before: {tl[i].strip()[:60]}")
    # "step N" only for the block's own numbered steps
    own = {int(m) for m in re.findall(r"(?m)^  (\d+)\.\s", text)}
    for m in re.finditer(r"\b[Ss]teps? (\d+)(?: to (\d+))?", "\n".join(tl[1:])):
        ns = [int(x) for x in m.groups() if x]
        if any(x not in own for x in ns): f.append(f"'{m.group(0)}' is not one of this block's numbered steps (a setup stage is 'the next part of setup')")
    # file names differ by more than one character
    names = sorted(set(re.findall(r"[\w.<>-]+ backup password \d \([^)]+\)\.txt|chronicle-backup-password-[\w<> -]+\.txt", text)))
    def dist(x, y):
        d = list(range(len(y) + 1))
        for i, cx in enumerate(x, 1):
            prev, d[0] = d[0], i
            for j, cy in enumerate(y, 1):
                prev, d[j] = d[j], min(d[j] + 1, d[j - 1] + 1, prev + (cx != cy))
        return d[len(y)]
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            if dist(names[i], names[j]) <= 1: f.append(f"file names differ in one character or less: {names[i]} / {names[j]}")
    # a command split over two lines
    for i in range(len(tl) - 1):
        if CMDLINE.match(tl[i]) and tl[i + 1].strip() and not CMDLINE.match(tl[i + 1]) and \
                len(tl[i + 1]) - len(tl[i + 1].lstrip()) == len(tl[i]) - len(tl[i].lstrip()):
            f.append(f"command split over two lines: {tl[i].strip()[:50]} / {tl[i + 1].strip()[:40]}")
    if shows and re.search(r"[│┃║]", text): f.append("side border on a screen that shows a command or a secret")
    # one key press that hides or destroys a secret: the key is named and is not Enter
    if kind in ("password", "choice", "continue", "normal"):
        ss = sentences(prose)
        for i, s in enumerate(ss):
            if re.search(r"\b(closes|forgets|no longer be shown|no longer in this window)\b", s):
                keys = re.findall(r"\bpress (\w+)", s + " " + (ss[i - 1] if i else ""), re.I)
                if not keys: f.append(f"hides or destroys a secret without naming the key in the same or the preceding sentence: {s}")
                elif any(k.lower() == "enter" for k in keys): f.append(f"Enter hides or destroys a secret: {s}")
        if kind == "password" and not re.search(r"press S\b", text): f.append("password screen does not name S as the key that closes it")
    return f

def main():
    text = SRC.read_text()
    results = [(n, check(n, b, k, c, body)) for n, b, k, c, body in blocks(text)]
    bad = [(n, f) for n, f in results if f]
    print(f"{len(results) - len(bad)} of {len(results)} blocks pass; {len(bad)} fail ({sum(len(f) for _, f in bad)} findings)")
    for n, f in bad:
        print(f"\n{n}")
        for x in f: print("  -", x)
    if not results: sys.exit("no blocks found")

if __name__ == "__main__":
    main()
