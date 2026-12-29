"""Trace browser storage and operator file access through local helpers and bindings."""

import ast
import re
from itertools import pairwise
from pathlib import PurePosixPath

import yaml
from storage_dependencies import ast_nodes, ast_nodes_text


def _edge(root, path, line, owner, medium, key, action, read):
    state = f"{medium}:{key}" if key else f"Unresolved {medium} key"
    op = f"{path.stem}.{owner}"
    return {"section": "Self-host" if medium == "file" else "Dashboard", "file": str(path.relative_to(root)),
            "line": line, "when": action, "from": state if read else op, "to": op if read else state,
            "kind": ("read" if read else "write") if key else "unresolved",
            "effect": ("Reads " if read else "Changes ") + state}


_KEY_TERM = r"""(?:[\w.]+|'[^'\\]*'|"[^"\\]*"|`[^`]*`)"""


def _browser(root):
    tree = root / "chronicle-web/src/modern"
    parsed = {}
    kinds = ["function_declaration", "lexical_declaration", "variable_declarator", "call_expression", "return_statement",
             "for_in_statement", "if_statement"]
    for suffix, language in (("ts", "TypeScript"), ("tsx", "Tsx")):
        files = [p for p in sorted(tree.rglob("*." + suffix)) if ".test." not in p.name
                 and "test" not in p.relative_to(tree).parts and "Storage" in p.read_text()]
        parsed.update(ast_nodes(root, files, language, kinds))
    for path in sorted(parsed):
        yield from _browser_file(root, path, parsed[path])


def _browser_file(root, path, sites):
    """Resolve file-local constants and key builders in their declaring functions."""
    scopes: list[tuple[int, str]] = []
    returns: dict[tuple[str, ...], list[str]] = {}
    constants: list[tuple[int, bool]] = []
    bindings, params, calls = {}, {}, []
    iterators, guard = {}, None
    additions: dict[tuple[tuple[str, ...], str], list[tuple[str, str | None]]] = {}
    argument_types, result_types = {}, {}
    for site in sites:
        span, text = site["range"]["byteOffset"], site["text"]
        while scopes and scopes[-1][0] <= span["start"]:
            scopes.pop()
        scope = tuple(name for _, name in scopes)
        kind = site["ruleId"]
        while constants and constants[-1][0] <= span["start"]:
            constants.pop()
        if kind == "lexical_declaration":
            constants.append((span["end"], text.startswith("const ")))
        elif kind == "for_in_statement" and (loop := re.match(r"for\s*\(const (\w+) of (\w+)\)", text)):
            # The iterator shadows names used earlier while populating the set.
            name = "<for@" + str(span["start"]) + ">"
            scopes.append((span["end"], name))
            params[scope + (name,)] = [loop[1]]
            iterators[scope + (name,), loop[1]] = loop[2]
        elif kind == "if_statement":
            check = re.fullmatch(r"if\s*\((\w+)\??\.startsWith\(([^)]+)\)\)\s*\{?\s*(\w+)\.add\(\1\);?\s*\}?", text)
            guard = (span["end"], check[3] + ".add", check[2]) if check else None
        elif kind == "call_expression":
            if call := re.fullmatch(r"([\w.]+)\s*\((.*)\)", text, re.DOTALL):
                calls.append((scope, site["range"]["start"]["line"] + 1, site["range"]["start"]["column"] + 1, call[1], call[2].strip()))
                if call[1].endswith(".add"):
                    prefix = guard[2] if guard and span["end"] <= guard[0] and call[1] == guard[1] else None
                    additions.setdefault((scope, call[1][:-4]), []).append((call[2], prefix))
        elif kind == "return_statement":
            returns.setdefault(scope, []).append(text[6:].strip().removesuffix(";"))
        elif function := re.match(r"(?:async\s+)?function\s+(\w+)\s*\(([^)]*)\)"
                                  r"|(\w+)\s*=\s*(?:async\s*)?(?:useCallback\()?\(([^)]*)\)\s*=>", text):
            name = function[1] or function[3]
            scopes.append((span["end"], name))
            arguments = function[2] if function[1] else function[4]
            params[scope + (name,)] = [arg.partition(":")[0].strip() for arg in arguments.split(",")]
            body = text[function.end():].strip()
            if typed := re.fullmatch(r"(\w+)\s*:\s*([A-Z]\w*)", arguments):
                argument_types[scope + (name,), typed[1]] = typed[2]
            if result := re.match(r":\s*(?:Promise<)?([A-Z]\w*)>?\s*\{", body):
                result_types[scope + (name,)] = result[1]
            if function[3] and not body.startswith("{"):
                returns[scope + (name,)] = [body]
        elif decl := re.fullmatch(r"(\w+)(?:\s*:[^=]+)?\s*=\s*(.*)", text, re.DOTALL):
            # Treat mutable names and conflicting declarations as opaque, even
            # when a literal initializer or a same-named outer constant exists.
            binding = scope, decl[1]
            bindings[binding] = decl[2] if constants and constants[-1][1] and binding not in bindings else None

    def lookup(scope, name):
        while scope and (scope, name) not in bindings and name not in params[scope]:
            scope = scope[:-1]
        return scope, bindings.get((scope, name))

    def medium(scope, name, seen=()):
        if name in seen:
            return None
        owner, value = lookup(scope, name)
        if value is not None:
            return medium(owner, value, (*seen, name))
        if (owner, name) in bindings or name in params.get(owner, ()):
            return None
        if match := re.fullmatch(r"(?:(?:window|globalThis)\.)?((?:local|session)Storage)", name):
            return match[1]

    def set_keys(scope, variable, seen):
        """A set may include both Map keys and arbitrary browser keys matching a prefix."""
        owner, seed = lookup(scope, variable)
        initial = re.fullmatch(r"new Set\((\w+)\.keys\(\)\)", seed or "")
        if not initial:
            return {"{dynamic}"}
        result = set()
        source = lookup(owner, initial[1])
        if not re.fullmatch(r"new Map(?:<.+>)?\(\)", source[1] or ""):
            result.add("{dynamic}")
        for caller, _, _, name, args in calls:
            if name == initial[1] + ".set" and lookup(caller, initial[1]) == source:
                result.update(values(caller, args.partition(",")[0], seen))
        for arg, prefix in additions.get((owner, variable), ()):
            if prefix:
                result.update(p + "*" for p in values(owner, prefix, seen))
            else:
                result.update(values(owner, arg, seen))
        return result or {"{dynamic}"}

    def returned_field(type_name, field, seen):
        """Follow a local typed result through a direct object or its lock callback."""
        result: set[str] = set()
        producers = [scope for scope, declared in result_types.items() if declared == type_name]
        if len(producers) != 1:
            return result
        producer = producers[0]
        for body in returns.get(producer, ()):
            owner, objects = producer, [body]
            if callback := re.fullmatch(r"(\w+)\s*\?\s*\1\.request\([^,]+,\s*(\w+)\)\s*:\s*\2\(\)", body):
                owner = (*producer, callback[2])
                objects = returns.get(owner, [])
            for literal in objects:
                member = re.search(r"(?:^\{|,)\s*" + re.escape(field) + r"\s*(?::\s*([^,}]+))?(?=[,}])", literal)
                if re.fullmatch(r"\{[^{}]+\}", literal) and member:
                    result.update(values(owner, member[1] or field, seen))
                else:
                    result.add("{dynamic}")
        return result

    # Keep the literal part of composite keys. Runtime-only expressions have no
    # resolved identity, even when another function uses the same variable name.
    def values(scope, expr, seen=(), bound=None):
        expr = expr.strip()
        dynamic = {"{" + (expr if re.fullmatch(r"[\w.]+", expr) else "dynamic") + "}"}
        if (scope, expr) in seen:
            return dynamic
        seen = (*seen, (scope, expr))

        def parts(text):
            return values(scope, text, seen, bound)

        if literal := re.fullmatch(r"""(['"])([^'"\\]*)\1""", expr):
            return {literal[2]}
        if re.fullmatch(r"`[^`]*`", expr):
            result = {""}
            for i, fragment in enumerate(re.split(r"\$\{([^{}]+)\}", expr[1:-1])):
                result = {a + b for a in result for b in (parts(fragment) if i % 2 else {fragment})}
            return result
        if choice := re.search(rf"\?\s*({_KEY_TERM})\s*:\s*({_KEY_TERM})$", expr):
            return parts(choice[1]) | parts(choice[2])
        if concat := re.fullmatch(rf"({_KEY_TERM})\s*\+\s*(.+)", expr):
            return {a + b for a in parts(concat[1]) for b in parts(concat[2])}
        if re.fullmatch(r"JSON\.stringify\(\w+\)", expr):
            return {"{" + expr + "}"}
        if builder := re.fullmatch(r"(\w+)\((.*)\)", expr):
            target = (builder[1],)
            if target in returns and len(params[target]) == 1:
                arguments = {params[target][0]: parts(builder[2])}
                return set().union(*(values(target, body, seen, arguments) for body in returns[target]))
        if bound and expr in bound:
            return bound[expr]
        if member := re.fullmatch(r"(\w+)\.(\w+)", expr):
            enclosing, _ = lookup(scope, member[1])
            if type_name := argument_types.get((enclosing, member[1])):
                return returned_field(type_name, member[2], seen) or dynamic
        owner, value = lookup(scope, expr)
        if iterator := iterators.get((owner, expr)):
            return set_keys(owner[:-1], iterator, seen)
        if value is not None:
            result = values(owner, value, seen, bound)
            return dynamic if result == {"{dynamic}"} else result
        if owner and expr in params[owner] and len(owner) == 1 and len(params[owner]) == 1:
            result = set()
            for caller, _, _, name, arg in calls:
                if name == owner[0] and caller != owner:
                    result.update(values(caller, arg, seen))
            if result:
                return result
        return dynamic

    def actor(scope):
        return next((part for part in reversed(scope) if not part.startswith("<for@")), "<module>")

    adapters: dict[str, set[tuple[bool, str, str]]] = {}
    for scope, line, column, name, arguments in calls:
        receiver, _, action = name.rpartition(".")
        if action not in {"getItem", "setItem", "removeItem", "key", "clear"}:
            continue
        store = medium(scope, receiver)
        if not store:
            continue
        read = action in {"getItem", "key"}
        if action in {"key", "clear"}:
            keys = {"*"}
        else:
            arg = arguments
            if action == "setItem":
                first = re.match(rf"({_KEY_TERM})\s*,", arguments)
                arg = first[1] if first else arguments.split(",", 1)[0]
            keys = values(scope, arg)
        for key in sorted(keys):
            symbolic = "{" in key or key.endswith("*")
            resolved = key == "*" or not symbolic or re.search(r"\w", re.sub(r"\{[^}]+\}", "", key))
            edge = _edge(root, path, line, actor(scope),
                         store, key if resolved else None, action, read)
            edge["column"] = column
            if symbolic and resolved:
                edge["effect"] += " (symbolic key family)"
            if not resolved:
                edge["effect"] += " " + key
            if resolved and len(scope) == 1:
                selector = action not in {"key", "clear"} and params[scope] == [arg]
                adapter = edge["to" if read else "from"]
                if selector and len(keys) > 1:
                    adapter += f" [{store}:{key}]"
                    edge["to" if read else "from"] = adapter
                adapters.setdefault(scope[0], set()).add((read, adapter, key if selector else ""))
            yield edge

    for scope, line, column, name, argument in calls:
        if not scope or name == scope[-1]:
            continue
        for read, adapter, key in sorted(adapters.get(name, ())):
            if key and key not in values(scope, argument):
                continue
            caller = f"{path.stem}.{actor(scope)}"
            start, end = (adapter, caller) if read else (caller, adapter)
            yield {"section": "Dashboard", "file": str(path.relative_to(root)), "line": line,
                   "column": column, "kind": "call", "from": start, "to": end,
                   "when": ("read" if read else "write") + " via " + name, "effect": f"{caller} calls {adapter}"}


class _Files(ast.NodeVisitor):
    """Index Python names and call sites without importing or running the operator."""
    def __init__(self, root):
        self.root = root
        self.paths, self.values, self.imports, self.iterators = {}, {}, {}, {}
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        self.calls: list[tuple[str, ast.Call]] = []
        self.callers: dict[str, list[tuple[str, ast.Call]]] = {}
        self.modules = {}
        self.records: set[str] = set()
        self.contexts = {}
        self.columns = {}
        self.yielded = {}
        self.alternatives = {}
        self.appended = {}
        self.swaps = {}
        self.guards = {}
        self.paired = {}
        self.glob_rows = {}
        self.by_key = {}
        self.branches: dict[ast.Call, list] = {}
        self.switches: dict[ast.AST, str] = {}
        self.active = {}
        package = root / "selfhost/chronicle_ops"
        scripts = root / "scripts"
        self.caller_dirs = {scripts, root / "selfhost/backup-image"}
        for path in [*sorted(package.rglob("*.py")), *sorted(p for d in self.caller_dirs for p in d.glob("*.py"))]:
            source = path.read_text()
            if path.parent in self.caller_dirs and not re.search(r"^\s*from chronicle_ops\b", source, re.MULTILINE):
                continue
            module = path.stem if path.parent in self.caller_dirs else ".".join(path.relative_to(package).with_suffix("").parts)
            self.paths[module] = path
            self.modules[module] = self.scope = module
            self.visit(ast.parse(source, filename=str(path)))
        self.shell_args: dict[str, list[set[str]]] = {}
        self.shell_owners: dict[str, str] = {}
        self.script_env: dict[tuple[str, str], set[str]] = {}
        self.module_args: dict[str, list[list[set[str]]]] = {}
        for script in (scripts / "publish-images.sh", scripts / "scan-selfhost-release-images.sh",
                       root / "tests/smoke/selfhost-release-smoke.sh"):
            if script.is_file() and script.resolve() == script:
                self.shell_callers(script)
        managed = list(self.compose_inputs())
        for script in sorted((root / "selfhost").glob("*.sh")):
            if script.is_file() and script.resolve() == script:
                self.module_invocations(script, managed)
        for scope, node in self.calls:
            name = self.symbol(scope, node.func)
            if name in self.functions:
                self.callers.setdefault(name, []).append((scope, node))
        self.backup_calls = list(self.backup_invocations())
        self.cli_routes: dict[str, list] = {}
        for target, route in self.inventory_invocations():
            self.cli_routes.setdefault(target, []).append(route)
        self.handoffs = list(self.update_handoffs())

        # Bind the file list forwarded through an inline callback, including a
        # local wrapper called with the full selection and a filtered subset.
        for fn, sites in self.callers.items():
            for _, site in sites:
                if not any(isinstance(arg, ast.Lambda) for arg in site.args):
                    continue
                bound = self.bindings(fn, site)
                for param, arg in bound.items():
                    if isinstance(arg, ast.Lambda) and len(arg.args.args) == 1:
                        source = self.callback_input(fn, param)
                        if source in bound:
                            for ref in ast.walk(arg.body):
                                if isinstance(ref, ast.Name) and ref.id == arg.args.args[0].arg:
                                    self.iterators[ref] = bound[source]

    def callback_input(self, fn, param):
        sources = set()
        for scope, call in self.calls:
            if not (scope == fn or scope.rpartition(".")[0] == fn) or not call.args or ast.unparse(call.func) != param:
                continue
            paths = self.paths_for(scope, call.args[0])
            if scope == fn:
                sources.update(paths)
            else:
                for outer, wrapper in self.callers.get(scope, ()):
                    if outer == fn:
                        sources.update(self.expand(paths, self.bindings(scope, wrapper), lambda arg: self.paths_for(fn, arg)))
        if len(sources) == 1 and (match := re.fullmatch(r"\{(\w+)\}", sources.pop())):
            return match[1]
        return None

    @staticmethod
    def shell_templates(script, prefix, argv, positions=(), inherited=(), script_dirs=(), initial=None):
        """Expand simple quoted path assignments before an invocation, without sourcing any shell."""
        def unknown(name):
            return {"{shell:" + (script + ":" if script else "") + name + "}"}

        values: dict[str, set[str]] = dict(initial or {})
        local = None
        slots = ()

        def render(text):
            # Keep both an optional override and the path used when it is absent.
            default = re.fullmatch(r"\$\{(\w+):-(.+)\}([/\w.-]*)", text)
            if default:
                choices = values.get(default[1], unknown(default[1])) | render(default[2])
                return {choice + default[3] for choice in choices}
            temporary = re.fullmatch(r'\$\((?:/usr/bin/)?mktemp (?:-d )?"(.+)"\)', text)
            if temporary:
                if len(re.findall(r"X{3,}", temporary[1])) != 1:
                    return set()
                text = re.sub(r"X{3,}", "{temporary}", temporary[1])
            text = re.sub(r"\$\(date -u \+[%\w:.-]+\)", "{strftime}", text)
            text = text.replace("$(python3 -c 'import uuid; print(uuid.uuid4().hex)')", "{uuid}")
            paths = {""}
            token = r"\$(?:\{(\w+)(?:([#%])([\w.-]+))?\}|(\w+))|((?:[\w./-]|\{(?:temporary|strftime|uuid)\})+)"
            while text:
                part = re.match(token, text)
                if not part:
                    return set()
                name, trim, affix, simple, literal = part.groups()
                pieces = {literal} if literal else values.get(name or simple, unknown(name or simple))
                if trim:
                    # A literal strip on an unknown release is still a transformed input.
                    if pieces == unknown(name):
                        pieces = unknown(name + trim + affix)
                    elif trim == "#":
                        if any(piece.startswith("{") for piece in pieces):
                            return set()
                        pieces = {piece.removeprefix(affix) for piece in pieces}
                    else:
                        if any(piece.endswith("}") for piece in pieces):
                            return set()
                        pieces = {piece.removesuffix(affix) for piece in pieces}
                if len(paths) > 1 and len(pieces) > 1:
                    return set()  # No proof that each pair of alternatives can occur together.
                paths = {base + piece for base in paths for piece in pieces}
                text = text[part.end():]
            return paths

        # Inline Python is also called from indented promotion blocks. Discard
        # earlier heredocs so Python assignments cannot shadow the shell ones.
        prefix = re.sub(r"(?ms)<<'(\w+)'[^\n]*\n.*?^\1$", "", prefix)
        call = prefix.rsplit("\n", 1)[-1]
        depth = len(call) - len(call.lstrip())
        lines = prefix.splitlines()
        start = max((i for i, line in enumerate(lines) if line.strip()
                     and len(line) - len(line.lstrip()) < depth), default=-1)
        for i, line in enumerate(lines):
            if re.fullmatch(r"\w+\(\) [{(]\s*(?:#.*)?", line):
                local, values, slots = values, {}, positions
                for key, value in inherited:
                    values[key] = render(value) or unknown(key)
            elif local is not None and line in ("}", ")"):
                values, local = local, None
            elif match := re.fullmatch(r'(\s*)(?:local )?(\w+)=(.*)', line):
                indent, name, rhs = match.groups()
                quoted = re.fullmatch(r'"(.+?)"(?: \|\| \{)?', rhs)
                if line.lstrip().startswith("local "):
                    quoted = re.fullmatch(r'"([^"]+)"(?: \w+(?:="[^"]*")?)*', rhs)
                temp = re.fullmatch(r'\$\(mktemp -d "[^"]+"\)', rhs)
                same_block = i > start and len(indent) == depth
                if name in values or (indent != ("  " if local is not None else "") and not same_block):
                    values[name] = unknown(name)
                elif quoted and quoted[1] == '$(dirname "${BASH_SOURCE[0]}")':
                    # The script may also be invoked outside the Compose mount.
                    values[name] = unknown(name).union(script_dirs)
                elif quoted and (slot := re.fullmatch(r"\$([1-9])", quoted[1])):
                    index = int(slot[1]) - 1
                    values[name] = slots[index] if local is not None and index < len(slots) else unknown(name)
                else:
                    values[name] = (render(quoted[1]) if quoted else render(rhs) if temp else set()) or unknown(name)
            elif re.match(r"\s*(?:shift\b|set --)", line):
                slots = ()
            elif reset := re.fullmatch(r"\s*(?:unset|local) (\w+)", line):
                if reset[1] in values:
                    values[reset[1]] = unknown(reset[1])
        return [render(arg) or unknown(arg) for arg in argv]

    def backup_databases(self, image, copies, content):
        """Only the matching gzip image, sourced env file and service can provide a DB default."""
        env = image.parent / "backup-image/env.sh"
        if "backup-image/env.sh" not in copies or not env.is_file() or env.resolve() != env:
            return
        script = env.read_text()
        choose = re.search(r'(?m)^if \[ "\$\{POSTGRES_DB_FILE\}" = "([^"]+)" \]; then\n'
                           r'  POSTGRES_DBS=\$\(echo "\$\{POSTGRES_DB\}" \| tr , " "\)$', script)
        if (not choose or re.findall(r'(?m)^ +POSTGRES_DB_FILE="([^"]+)"', content) != [choose[1]]
                or re.search(r'(?m)^\s*(?:export )?POSTGRES_DB(?:_FILE)?=', script)
                or len(re.findall(r'(?m)^\s*(?:export )?POSTGRES_DBS=', script)) != 2
                or re.search(r'\bCHRONICLE_BACKUP_ENGINE=restic\b', content)):
            return
        specs = self.values.get(("images", "SOURCE_IMAGES"), ())
        if len(specs) != 1 or not isinstance(specs[0], (ast.List, ast.Tuple)):
            return
        for spec in specs[0].elts:
            if not isinstance(spec, ast.Call) or ast.unparse(spec.func) != "SourceImage":
                continue
            fields = {kw.arg: kw.value.value for kw in spec.keywords if isinstance(kw.value, ast.Constant)}
            overlay = fields.get("overlay")
            if (fields.get("dockerfile") != image.name or not isinstance(overlay, str)
                    or not re.fullmatch(r"overlays/[\w-]+\.yml", overlay)):
                continue
            config = image.parent / overlay
            if not config.is_file() or config.resolve() != config:
                continue
            for service in (yaml.safe_load(config.read_text()) or {}).get("services", {}).values():
                if not isinstance(service, dict) or not isinstance(settings := service.get("environment"), dict):
                    continue
                variable = re.fullmatch(r"\$\{(\w+):\?[^}]+\}", str(service.get("image")))
                if (not variable or variable[1] != fields.get("variable") or "POSTGRES_DB_FILE" in settings
                        or settings.get("CHRONICLE_BACKUP_ENGINE", "gzip") != "gzip"):
                    continue
                db = re.fullmatch(r"\$\{POSTGRES_DB:-([\w-]+(?:,[\w-]+)*)\}", str(settings.get("POSTGRES_DB")))
                if db:
                    yield from db[1].split(",")

    def backup_invocations(self):
        """Follow the scheduled dump through selfcheck.sh, retaining standalone CLI inputs."""
        scope = "selfcheck.main"
        main = self.functions.get(scope)
        folder = self.root / "selfhost/backup-image"
        shell, wrapper = folder / "backup.sh", folder / "selfcheck.sh"
        if (not main or any(not p.is_file() or p.resolve() != p for p in (shell, wrapper))
                or self.paths.get("selfcheck") != folder / "selfcheck.py"):
            return
        statements = {ast.unparse(n) for n in main.body if isinstance(n, ast.Assign)}
        if not {"args = sys.argv[1:] if args is None else args",
                "mode, database, filename, *options = args"} <= statements:
            return
        # The stage directory is the Python command's stdout, not the published /last directory.
        outputs = [n.args[0] for branch in main.body if isinstance(branch, ast.If)
                   and ast.unparse(branch.test) == "args == ['stage']"
                   for n in ast.walk(branch) if isinstance(n, ast.Call) and ast.unparse(n.func) == "print"
                   and len(n.args) == 1 and not n.keywords]
        if len(outputs) != 1:
            return
        stages = self.paths_for(scope, outputs[0])
        forwarding = wrapper.read_text()
        if (not forwarding.rstrip().endswith('\nexec python3 "${script_dir}/selfcheck.py" "$@"')
                or re.findall(r'^script_dir=(.*)$', forwarding, re.MULTILINE) != ['"$(cd "$(dirname "$0")" && pwd -P)"']
                or re.search(r"(?m)^\s*(?:shift\b|set --)", forwarding)):
            return
        nodes = ast_nodes_text(self.root, shell.read_text(), "Bash",
                               ["command", "variable_assignment", "while_statement", "unset_command", "for_statement"])
        # Use each image's pair of defaults together. A custom environment remains possible.
        defaults: list[dict[str, str]] = [{}]
        for image in sorted(folder.parent.glob("Dockerfile.backup*")):
            if not image.is_file() or image.resolve() != image:
                continue
            content = image.read_text()
            copies = {item for row in re.findall(r"(?m)^COPY (.*) /$", content) for item in row.split()}
            if all("backup-image/" + p.name in copies for p in (wrapper, shell, self.paths["selfcheck"])):
                values = dict(re.findall(r'(?m)^ +(BACKUP_DIR|BACKUP_SUFFIX)="([./\w-]+)" \\$', content))
                defaults.append(values)
                defaults.extend({**values, "DB": db} for db in self.backup_databases(image, copies, content))
        for node in nodes:
            if node["ruleId"] != "command":
                continue
            launch = re.fullmatch(r'timeout [^;\n]+ "\$\(dirname "\$0"\)/selfcheck\.sh" dump "(\$\w+)" '
                                  r'"(\$stage/\$\w+)"(?: .*)?', node["text"])
            if not launch:
                continue
            line = node["range"]["start"]["line"] + 1
            variable = launch[2].split("$")[-1]
            prior = [n for n in nodes if n["range"]["start"]["line"] < line - 1]
            writes = [n["text"] for n in prior if n["ruleId"] == "variable_assignment"]
            if ([s for s in writes if s.startswith(("check=", "stage="))] != [
                    'check="$(dirname "$0")/selfcheck.py"', 'stage=""',
                    'stage=$(timeout --kill-after=5 20 python3 "$check" stage)']
                    or any(s.startswith(("BACKUP_SUFFIX=", "BACKUP_DIR=")) for s in writes)
                    or any(n["ruleId"] == "unset_command" for n in prior)):
                continue
            # Both the initial filename and the retry assignment can reach this invocation.
            definitions = [n for n in prior if n["ruleId"] == "variable_assignment"
                           and n["text"].startswith(variable + "=")]
            if not definitions or len(definitions) > 2:
                continue
            if len(definitions) == 2 and not any(
                    n["ruleId"] == "while_statement" and definitions[1]["text"] in n["text"]
                    and definitions[0]["range"]["start"]["line"] < n["range"]["start"]["line"]
                    for n in nodes):
                continue
            caller = f"{shell.name}@{line}"
            self.paths[caller] = shell
            self.modules[caller] = caller
            call = ast.Call(func=ast.Name(id="main"), args=[], keywords=[], lineno=line, col_offset=0)
            for default in defaults:
                if "DB" in default and (launch[1] != "$DB"
                        or any(s.startswith(("DB=", "POSTGRES_DBS=")) for s in writes)
                        or not any(n["ruleId"] == "command" and n["text"] == 'source "$(dirname "$0")/env.sh"'
                                   for n in prior)
                        or not any(n["ruleId"] == "for_statement" and n["text"].startswith("for DB in ${POSTGRES_DBS}; do")
                                   and n["range"]["end"]["line"] >= line for n in prior)):
                    continue
                for stage in stages:
                    root, _, suffix = stage.partition("/")
                    if not root.startswith("$") or not suffix:
                        continue
                    initial = {"stage": {default.get(root[1:], root) + "/" + suffix}}
                    if "BACKUP_SUFFIX" in default:
                        initial["BACKUP_SUFFIX"] = {default["BACKUP_SUFFIX"]}
                    if "DB" in default:
                        initial["DB"] = {default["DB"]}
                    for assignment in definitions:
                        value = re.fullmatch(r'\w+="([\w.${}-]+)"', assignment["text"])
                        if value:
                            leaf = self.shell_templates(shell.name, "", [value[1]], initial=initial)[0]
                            db, files = self.shell_templates(shell.name, "", launch.groups(),
                                                             initial={**initial, variable: leaf})
                            yield caller, call, {"args[1]": db, "args[2]": files}

    def inventory_invocations(self):
        """Bind each --inventory argument to the script that consumes it, including CI's alternate tree."""
        ci = self.root / "scripts/local-ci.sh"
        if not ci.is_file() or ci.resolve() != ci:
            return
        text = ci.read_text()
        if 'ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"' not in text.splitlines():
            return
        wrapper = self.root / "tests/security/lib/selfhost-python.sh"
        python = False
        if ('source "$ROOT_DIR/tests/security/lib/selfhost-python.sh"' in text.splitlines()
                and wrapper.is_file() and wrapper.resolve() == wrapper and not re.search(r'\bselfhost_python\(\)', text)):
            bodies = re.findall(r'(?ms)^selfhost_python\(\) \{\n(.*?)^\}', wrapper.read_text())
            python = len(bodies) == 1 and bool(re.fullmatch(
                r'(?:[ \t]*\w+=(?:"[^"]+"|\w+) )*(?:\\\n)?\s*python3 -s "\$@"\s*', bodies[0]))
        consumers = {}
        for scope in self.shell_args:
            shell = self.paths[scope]
            if shell.name != "scan-selfhost-release-images.sh":
                continue
            if re.search(r'(?m)^if \[\[ "\$\{1:-\}" == --inventory \]\]; then\n.+\n  inventory=\$2\n  shift 2\nfi$',
                         shell.read_text()):
                consumers["bash", shell.name] = (scope, "{shell:inventory}")
        for scope, node in self.calls:
            if (python and scope == "check-runtime-images.main" and ast.unparse(node.func) == "parser.add_argument"
                    and node.args and ast.unparse(node.args[0]) == "'--inventory'"
                    and not any(k.arg == "dest" for k in node.keywords)
                    and [ast.unparse(v) for v in self.values.get((scope, "args"), ())] == ["parser.parse_args(argv)"]):
                consumers["selfhost_python", self.paths[self.modules[scope]].name] = (scope, "{args.inventory}")
        if not consumers:
            return
        for block in ast_nodes_text(self.root, text, "Bash", ["function_definition"]):
            body = block["text"]
            if " --inventory " not in body:
                continue
            for command in ast_nodes_text(self.root, body, "Bash", ["command"]):
                run = re.fullmatch(r'(?:\w+="\$\w+" )*(bash|selfhost_python) "\$ROOT_DIR/scripts/([\w.-]+)" '
                                   r'--inventory "(\$\w+/[\w./-]+)"', command["text"])
                if not run or (run[1], run[2]) not in consumers:
                    continue
                prefix = body.encode()[:command["range"]["byteOffset"]["start"]].decode()
                bases = self.shell_templates(ci.name, prefix, [run[3]])[0]
                scope, token = consumers[run[1], run[2]]
                line = block["range"]["start"]["line"] + command["range"]["start"]["line"] + 1
                caller = f"{ci.name}@{line}"
                self.paths[caller] = ci
                self.modules[caller] = caller
                site = ast.Call(func=ast.Name(id=run[1]), args=[], keywords=[], lineno=line, col_offset=0)
                yield scope, (caller, site, token, {b.removeprefix("{shell:" + ci.name + ":ROOT_DIR}/") for b in bases})

    def update_handoffs(self):
        """Trace the internal update flag to its value before exec changes the working directory."""
        launcher = self.root / "selfhost/chronicle"
        if not launcher.is_file() or launcher.resolve() != launcher:
            return
        text = launcher.read_text()
        dispatch = re.findall(r"(?ms)^cmd_update\(\) \{\n(.*?)^\}", text)
        run = re.findall(r"(?ms)^ops_python\(\) \{\n(.*?)^\}", text)
        if (len(dispatch) != 1 or len(run) != 1 or not re.search(r'(?m)^\s*update\)\s+cmd_update "\$@" ;;$', text)
                or re.findall(r'(?m)^\s*(shift\b.*|set --.*|ops_python .*)$', dispatch[0]) != [
                    "shift || true", 'ops_python update "$@"']
                or not re.search(r'(?m)^\s*\*\)\s+set -- -m chronicle_ops "\$@" ;;$', run[0])
                or not run[0].rstrip().endswith(' "$launch" python3 "$@"')):
            return
        if not any(owner == "__main__.argument_parser" and ast.unparse(node.func) == "child.add_argument"
                   and node.args and ast.unparse(node.args[0]) == "'--apply-from'"
                   and not any(k.arg == "dest" for k in node.keywords) for owner, node in self.calls):
            return
        parses = self.values.get(("__main__.main", "options"), ())
        if [ast.unparse(v) for v in parses] != ["argument_parser().parse_args(args)"]:
            return
        for scope, call in self.calls:
            if (ast.unparse(call.func) != "os.execv" or len(call.args) != 2
                    or not isinstance(call.args[1], ast.List) or len(call.args[1].elts) != 4):
                continue
            command, action, flag, value = call.args[1].elts
            if (ast.unparse(command) != ast.unparse(call.args[0]) or ast.unparse(action) != "'update'"
                    or ast.unparse(flag) != "'--apply-from'" or not isinstance(command, ast.Name)
                    or [ast.unparse(v) for v in self.values.get((scope, command.id), ())] != ["str(candidate / 'chronicle')"]):
                continue
            for raw in self.paths_for(scope, value):
                for base, calls in self.trace(scope, raw, call.lineno):
                    if not calls or "{dynamic}" in base:
                        continue
                    inherited = any(
                        isinstance(stmt, ast.Assign) and ast.unparse(stmt.targets[0]) == "os.environ['CHRONICLE_UPDATE_STATE']"
                        and site in ast.walk(next_stmt)
                        for owner, site in calls if owner in self.functions
                        for block in ast.walk(self.functions[owner]) if isinstance(body := getattr(block, "body", None), list)
                        for stmt, next_stmt in pairwise(body))
                    if base == ".":
                        base = "{cwd:" + calls[-1][0] + "}"
                    yield base, ((scope, call), *calls), inherited

    def compose_inputs(self):
        """Follow service environment paths and -e overrides into mounted scripts."""
        for overlay in (self.root / "selfhost/overlays").glob("*.yml"):
            if not overlay.is_file() or overlay.resolve() != overlay:
                continue
            for svc in (yaml.safe_load(overlay.read_text()) or {}).get("services", {}).values():
                if not isinstance(svc, dict) or not isinstance(svc.get("environment"), dict):
                    continue
                for mount in svc.get("volumes", ()):
                    if not isinstance(mount, str) or not (match := re.match(r"\./([\w-]+\.sh):/", mount)):
                        continue
                    for key, value in svc["environment"].items():
                        if isinstance(value, str) and re.fullmatch(r"/[\w./-]+", value):
                            self.script_env.setdefault((match[1], key), set()).add(value)
        config = self.root / "selfhost/docker-compose.yml"
        if not config.is_file() or config.resolve() != config:
            return
        services = (yaml.safe_load(config.read_text()) or {}).get("services", {})
        for scope, call in self.calls:
            if (scope not in self.functions or ast.unparse(call.func) != "self.dc" or not call.args
                    or not isinstance(call.args[-1], ast.Starred)):
                continue
            # A final append supplies both the override and service to this invocation.
            body = self.functions[scope].body
            prior = [stmt for stmt in body if stmt.lineno < call.lineno]
            if not prior or not isinstance(append := prior[-1], ast.AugAssign) or not isinstance(append.op, ast.Add):
                continue
            if ast.unparse(append.target) != ast.unparse(call.args[-1].value) or not isinstance(append.value, ast.List):
                continue
            args = append.value.elts
            if not args or not isinstance(args[-1], ast.Constant):
                continue
            service = services.get(args[-1].value, {})
            entry = service.get("entrypoint")
            if not isinstance(entry, list) or not entry or not isinstance(entry[-1], str) or not entry[-1].startswith("/"):
                continue
            scripts = {mount.partition(":")[0].removeprefix("./") for mount in service.get("volumes", ())
                       if isinstance(mount, str) and mount.split(":")[1:2] == entry[-1:]}
            for script in scripts:
                yield script, None, str(PurePosixPath(entry[-1]).parent)
            for before, arg in pairwise(args[:-1]):
                if not (isinstance(before, ast.Constant) and before.value == "-e" and isinstance(arg, ast.BinOp)
                        and isinstance(arg.op, ast.Add) and isinstance(arg.left, ast.Constant)
                        and isinstance(arg.left.value, str) and isinstance(arg.right, ast.Attribute) and arg.right.attr == "name"):
                    continue
                name, _, folder = arg.left.value.partition("=")
                if not folder.startswith("/") or not folder.endswith("/"):
                    continue
                for script in scripts:
                    for leaf in self.paths_for(scope, arg.right):
                        if leaf != "{dynamic}":
                            yield script, name, folder + leaf

    def module_invocations(self, path, managed):
        """Bind positional arguments to the matching Python CLI branch, one invocation at a time."""
        source = path.read_text()
        self.inline_python(path, source, path.name)
        folders = {target for script, key, target in managed if script == path.name and key is None}
        command = r'python3 -m chronicle_ops\.(\w+)'
        wrapper = r'(?m)^(\w+)\(\) \{\s*(?:\w+=\S+ )*' + command + r' "\$@"\s*\}'
        wrappers = dict(re.findall(wrapper, source))
        invoke = r"^[ \t]*(?:\w+=\S+ )*" + command
        if wrappers:
            invoke += r"|^[ \t]*(" + "|".join(wrappers) + ")"
        args = r'[ \t]+(?:\\\n[ \t]+)?((?:--[\w-]+ )?(?:"\$\w+"[ \t]*)+)'
        for run in re.finditer("(?:" + invoke + ")" + args, source, re.MULTILINE):
            module = run[1] or wrappers[run[2]]
            argv = re.findall(r'--[\w-]+|\$\w+', run.groups()[-1])
            switch = argv[0] if argv[0].startswith("--") else ""
            line = source.count("\n", 0, run.start()) + 1
            caller = f"{path.name}@{line}"
            for scope, node in self.calls:
                if scope != module or self.switches.get(node) != switch:
                    continue
                name = self.symbol(scope, node.func)
                if name not in self.functions:
                    continue
                self.paths[caller] = path
                self.modules[caller] = caller
                arguments = self.shell_templates(path.name, source[:run.start()], argv, script_dirs=folders)
                for script, key, target in managed:
                    for choices in arguments:
                        if key and script == path.name and "{shell:" + script + ":" + key + "}" in choices:
                            choices.add(target)
                self.shell_args[caller] = arguments
                call = ast.Call(func=node.func, args=node.args, keywords=node.keywords, lineno=line, col_offset=0)
                self.callers.setdefault(name, []).append((caller, call))

    def shell_callers(self, path):
        """Bind simple shell arguments without executing the script or expanding its variables."""
        source = path.read_text()
        for run in re.finditer(r'python3 -m chronicle_ops\.(\w+) ((?:--[\w-]+ )?(?:"\$\w+" *)+)', source):
            switches = re.findall(r'--[\w-]+|\$\w+', run[2])
            self.module_args.setdefault(run[1], []).append(self.shell_templates("", source[:run.start()], switches))
        self.inline_python(path, source, "")

    @staticmethod
    def shell_dispatch(source, nodes):
        """Propagate unique path assignments at a case-selected invocation through direct calls."""
        definitions = {n["text"].partition("(")[0]: n for n in nodes if n["ruleId"] == "function_definition"}
        commands = [n for n in nodes if n["ruleId"] == "command"]
        calls: dict[str, set[str]] = {}
        sites: dict[str, list[tuple[str, str]]] = {}

        def enclosing(node):
            line = node["range"]["start"]["line"]
            return next((key for key, fn in definitions.items()
                         if fn["range"]["start"]["line"] <= line <= fn["range"]["end"]["line"]), "")

        parents = {n["range"]["start"]["line"]: enclosing(n) for n in commands}
        assignments = [n for n in nodes if n["ruleId"] in ("variable_assignment", "unset_command") and not enclosing(n)]
        for command in commands:
            parent = parents[command["range"]["start"]["line"]]
            calls.setdefault(parent, set()).add(command["text"].split()[0])
        for command in commands:
            dispatch = re.fullmatch(r'"\$(\w+)"', command["text"])
            line = command["range"]["start"]["line"]
            if not dispatch or parents[line]:
                continue
            prefix = source.encode()[:command["range"]["byteOffset"]["start"]].decode()
            # A reassigned handler or nonliteral arm cannot prove the dispatch.
            selector = dispatch[1]
            arms = [n for n in nodes if n["ruleId"] == "case_statement" and n["range"]["end"]["line"] < line
                    and re.search(rf"\b{selector}=", n["text"])]
            if len(arms) != 1:
                continue
            roots = re.findall(rf"\)\s*{selector}=(\w+)\s*;;", arms[0]["text"])
            before = [n["text"] for n in assignments if n["range"]["start"]["line"] < line]
            if not roots or len(roots) != sum(bool(re.match(rf"{selector}=|unset .*\b{selector}\b", t)) for t in before):
                continue
            roots.extend(re.findall(r"^trap (\w+) EXIT$", prefix, re.MULTILINE))
            for key, value in re.findall(r'^(\w+)="(\$\{?\w+\}?/[^"]+)"$', prefix, re.MULTILINE):
                if sum(bool(re.match(rf"{key}=|unset .*\b{key}\b", text)) for text in before) != 1:
                    continue
                pending = roots.copy()
                seen = set()
                while pending:
                    name = pending.pop()
                    if name in seen or name not in definitions:
                        continue
                    seen.add(name)
                    if re.search(rf"\b{key}=|\b(?:local|unset|declare) [^\n]*\b{key}\b", definitions[name]["text"]):
                        continue
                    sites.setdefault(name, []).append((key, value))
                    pending.extend(calls.get(name, ()))
        return {line: sites[parent] for line, parent in parents.items() if parent in sites}

    @staticmethod
    def run_directories(source):
        return re.findall(r'^(\w+)="(\$\{[^"]+:-[^"]+\}|\$\((?:/usr/bin/)?mktemp -d "[^"]+"\))"$',
                          source, re.MULTILINE)

    def smoke_selected(self, rows, source, name, selection=None):
        """Require the comprehension to pass the original row through known name filters."""
        if not isinstance(rows, ast.ListComp) or len(rows.generators) != 1:
            return False
        loop = rows.generators[0]
        if (loop.is_async or not isinstance(loop.target, ast.Name) or ast.unparse(loop.iter) != source
                or ast.unparse(rows.elt) != loop.target.id):
            return False
        key = loop.target.id if source == "names" else loop.target.id + "['name']"
        tests = loop.ifs.copy()
        while tests:
            test = tests.pop()
            if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
                tests.extend(test.values)
                continue
            if not isinstance(test, ast.Compare) or len(test.ops) != 1 or ast.unparse(test.left) != key:
                return False
            op, value = test.ops[0], test.comparators[0]
            # The operator may request any declared name. Other dynamic filters prove no route.
            if selection is not None and ast.unparse(value) == "names":
                value = selection
                if isinstance(op, ast.In) and (ast.unparse(value) == "names"
                                               or self.smoke_selected(value, "names", name)):
                    continue
            if isinstance(op, (ast.Eq, ast.NotEq)):
                choices = [value]
            elif isinstance(op, (ast.In, ast.NotIn)) and isinstance(value, (ast.Set, ast.List, ast.Tuple)):
                choices = value.elts
            else:
                return False
            literals = [v.value for v in choices if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            if len(literals) != len(choices) or (name in literals) == isinstance(op, (ast.NotEq, ast.NotIn)):
                return False
        return True

    def smoke_workers(self, path, nodes):
        """Follow the plan -> worker argv and sourced resources without running the driver."""
        workers: dict = {}
        functions = {n["text"].partition("(")[0]: n["text"] for n in nodes if n["ruleId"] == "function_definition"}
        main, worker = functions.get("main", ""), functions.get("run_worker", "")
        driver = path.with_name("selfhost_smoke.py")
        if not driver.is_file() or driver.resolve() != driver:
            return workers
        commands = {n["text"] for n in nodes if n["ruleId"] == "command"}
        if (not {'python3 "$SMOKE_DRIVER" plan "$RUN_DIR" "$ROOT_DIR" "$PROJECT"',
                 'python3 "$SMOKE_DRIVER" run "$RUN_DIR" "$SMOKE_SCRIPT"', 'run_worker "$@"',
                 'source "$RUN_DIR/resources.sh"'} <= commands
                or not re.search(r'if \[\[ "\$\{1:-\}" == --drill \]\]; then\s+run_worker "\$@"', main)
                or re.findall(r'^BASE_RUN_DIR=(.*)$', main, re.MULTILINE) != ['"$RUN_DIR"']
                or 'DRILL="$2"' not in worker or 'BASE_RUN_DIR="$3"' not in worker
                or re.search(r'\b(?:shift|set --|unset)\b', worker)):
            return workers
        for key, target in (("SMOKE_DRIVER", driver), ("SMOKE_SCRIPT", path)):
            if set(re.findall(rf'^{key}=(.*)$', main, re.MULTILINE)) != {'"$ROOT_DIR/' + str(target.relative_to(self.root)) + '"'}:
                return workers
        roots = [(key, val) for key, val in self.run_directories(main) if key in ("RUN_PARENT", "RUN_DIR")]
        folders = re.findall(r'^  RUN_DIR="(\$BASE_RUN_DIR/\$DRILL)"$', worker, re.MULTILINE)
        if ([key for key, _ in roots] != ["RUN_PARENT", "RUN_DIR"] or not folders
                or len(re.findall(r'\b(?:DRILL|BASE_RUN_DIR|RUN_DIR)=', worker)) != 3):
            return workers

        tree = ast.parse(driver.read_text(), filename=str(driver))
        plans = [n.value for n in tree.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "DRILLS"]
        if len(plans) != 1 or not isinstance(plans[0], ast.List):
            return workers
        functions_py = {fn.name: fn for fn in tree.body if isinstance(fn, ast.FunctionDef)}
        if "main" not in functions_py or "run_drills" not in functions_py:
            return workers
        calls = {key: [n for n in ast.walk(fn) if isinstance(n, ast.Call)] for key, fn in functions_py.items()}
        assignments = [n for n in ast.walk(functions_py["main"]) if isinstance(n, ast.Assign)]
        allocations = [n.value for n in assignments if ast.unparse(n.targets[0]) == "plan"
                       and isinstance(n.value, ast.Call) and ast.unparse(n.value.func) == "allocate"]
        selectors = [n.value for n in assignments if ast.unparse(n.targets[0]) == "names"]
        pending = [n.value for n in ast.walk(functions_py["run_drills"]) if isinstance(n, ast.Assign)
                   and ast.unparse(n.targets[0]) == "pending"]
        launch = [ast.unparse(c.args[0]) for c in calls.get("run_drills", [])
                  if ast.unparse(c.func) == "subprocess.Popen" and c.args]
        routes = {ast.unparse(c) for c in calls.get("main", [])}
        writers = calls.get("write_resources", [])
        if (launch != ["['bash', str(script), '--drill', drill['name'], str(run)]"]
                or not {"write_resources(drill, run / drill['name'])", "run_drills(Path(args[0]), Path(args[1]))"} <= routes
                or len(allocations) != 1 or not allocations[0].args or len(pending) != 1
                or not any(ast.unparse(c.func) == "(directory / 'resources.sh').write_text" for c in writers)):
            return workers
        selection = selectors[0] if len(selectors) == 1 and selectors[0].lineno < allocations[0].lineno else None
        if selection is not None and ast.unparse(selection) == "select_drills(os.environ)":
            selector = functions_py.get("select_drills")
            if not selector:
                return workers
            returns = [n.value for n in ast.walk(selector) if isinstance(n, ast.Return)]
            stores = [n for n in ast.walk(selector) if isinstance(n, ast.Name) and n.id == "names"
                      and isinstance(n.ctx, ast.Store)]
            requested = [n for n in selector.body if isinstance(n, ast.If) and ast.unparse(n.test) == "requested"]
            if (len(returns) != 1 or len(stores) != 2 or len(requested) != 1
                    or not any(isinstance(n, ast.Starred) and ast.unparse(n.value) == "dict.fromkeys(requested.split(','))"
                               for n in ast.walk(requested[0]))):
                return workers
            selection = returns[0]
        fields = {kw.arg: ast.unparse(kw.value) for call in writers
                  if ast.unparse(call.func) == "dict" for kw in call.keywords}
        fresh, _, cloned = worker.partition("\n  else\n")
        dispatch = (fields.get("DRILL_FUNCTION") == "drill['function'] or ''"
                    and not re.search(r'\bDRILL_FUNCTION=', worker)
                    and all(re.search(r'^\s*"\$DRILL_FUNCTION"$', branch, re.MULTILINE) for branch in (fresh, cloned)))
        snapshot = (fields.get("NEEDS_SNAPSHOT") == "str(drill['state'] == SNAPSHOT).lower()"
                    and 'if [[ "$NEEDS_SNAPSHOT" == false ]]; then' in fresh and 'NEEDS_SNAPSHOT=' not in worker)
        for row in plans[0].elts:
            if not isinstance(row, ast.Call) or ast.unparse(row.func) != "dict" or row.args:
                continue
            record = {kw.arg: kw.value for kw in row.keywords}
            name = getattr(record.get("name"), "value", None)
            handler = getattr(record.get("function"), "value", None)
            if (None in record or not isinstance(name, str) or not re.fullmatch(r"[\w-]+", name)
                    or not self.smoke_selected(allocations[0].args[0], "DRILLS", name, selection)
                    or not self.smoke_selected(pending[0], "plan", name)):
                continue
            bindings = [roots[0], ("BASE_RUN_DIR", roots[1][1]), ("DRILL", name), ("RUN_DIR", folders[0])]
            if snapshot and isinstance(record.get("state"), ast.Name) and ast.unparse(record["state"]) == "SNAPSHOT":
                workers.setdefault("run_worker", []).append(bindings)
            if (dispatch and isinstance(handler, str) and handler in functions
                    and not re.search(r'\bRUN_DIR=|\b(?:local|unset) .*\bRUN_DIR\b', functions[handler])):
                workers.setdefault(handler, []).append(bindings)
        return workers

    def shell_positions(self, script, source, nodes, line, contexts, module, workers):
        """Keep each direct invocation separate, including an unknown vector for unsupported arguments."""
        owner = next((n for n in nodes if n["ruleId"] == "function_definition"
                      and n["range"]["start"]["line"] < line <= n["range"]["end"]["line"] + 1), None)
        if not owner or not (name := re.match(r"(\w+)\(\)", owner["text"])):
            return
        if sum(n["ruleId"] == "function_definition" and n["text"].startswith(name[1] + "()") for n in nodes) > 1:
            return
        self.shell_owners[module] = name[1]
        for node in nodes:
            if node["ruleId"] != "command" or node["text"].split(None, 1)[0] != name[1]:
                continue
            args = node["text"][len(name[1]):]
            start = node["range"]["start"]["line"]
            inherited = contexts.get(start, ())
            if not args:
                # Only the adjacent, unconditional global assignments of a direct predecessor.
                prev = source.splitlines()[start - 1].strip() if start else ""
                caller = next((n for n in nodes if n["ruleId"] == "function_definition"
                               and n["range"]["start"]["line"] < start <= n["range"]["end"]["line"]), None)
                outer = "\n".join(source.splitlines()[caller["range"]["start"]["line"]:start - 1]) if caller else ""
                plans = workers.get(caller["text"].partition("(")[0], ()) if caller else ()
                if caller and plans and caller["text"].startswith("run_worker()") and "  else" not in outer.splitlines():
                    plans = ()
                definitions = [n for n in nodes if n["ruleId"] == "function_definition"
                               and n["text"].startswith(prev + "() {")]
                if len(definitions) == 1 and re.fullmatch(r"\w+", prev) and any(
                        n["ruleId"] == "command" and n["text"] == prev and n["range"]["start"]["line"] == start - 1
                        for n in nodes):
                    body = definitions[0]["text"]
                    bindings = [(key, value) for key, value in re.findall(r'^  (\w+)="([^"]+/[^"]+)"$', outer, re.MULTILINE)
                                if len(re.findall(rf"\b{key}=", outer + body)) == 1]
                    after = [(key, value) for key, value in re.findall(r'^  (\w+)="([^"]+)"$', body, re.MULTILINE)
                             if len(re.findall(rf"\b{key}=", body)) == 1
                             and not re.search(rf"\blocal [^\n]*\b{key}\b", body)]
                    yield (), bindings + after
                    for plan in plans:
                        yield (), plan + after
                    continue
                # The direct caller can create its run directory before entering the helper.
                if not script and outer:
                    inherited = self.run_directories(outer)
                    for plan in plans:
                        yield (), plan
            if not re.fullmatch(r'(?:\s+(?:"[\w${}./#%-]+"|[\w./-]+))+', args):
                yield (), inherited
                continue
            prefix = source.encode()[:node["range"]["byteOffset"]["start"]].decode()
            yield self.shell_templates(script, prefix, [arg.strip('"') for arg in args.split()], inherited=inherited), inherited

    def inline_python(self, path, source, script):
        nodes = None
        contexts: dict = {}
        workers: dict = {}
        callers = source
        kinds = ["function_definition", "command", "case_statement", "variable_assignment", "unset_command"]
        blocks = (r"python3 (?:-|/dev/fd/(?P<fd>\d+)) (?P<args>[^\n]+?) (?(fd)(?P=fd))<<'(?P<tag>\w+)'\n"
                  r"(?P<body>.*?)\n(?P=tag)\n|python3 -c '\n([^']*)\n' ([^\n]*)")
        for run in re.finditer(blocks, source, re.DOTALL):
            body, args = (run["body"], run["args"]) if run["body"] else (run[5], run[6])
            if not body or not ("from chronicle_ops." in body or "runpy.run_path(" in body
                                or script and "from pathlib import Path" in body):
                continue
            args = args.removesuffix(" 2>&1")
            if not re.fullmatch(r'(?:(?:"[\w${}./:*-]+"|[.\w/-]+) *)+', args):
                continue
            line = source.count("\n", 0, run.start()) + 1
            module = f"{path.name}@{line}"
            self.paths[module] = path
            self.modules[module] = self.scope = module
            if nodes is None:
                nodes = ast_nodes_text(self.root, source, "Bash", kinds)
                if path.name == "selfhost-release-smoke.sh":
                    workers = self.smoke_workers(path, nodes)
                if script:
                    for item in nodes.copy():
                        include = re.fullmatch(r'source "\$(\w+)/([\w-]+\.sh)"', item["text"])
                        if not include or item["ruleId"] != "command":
                            continue
                        library = path.with_name(include[2])
                        if not library.is_file() or library.resolve() != library:
                            continue
                        if not re.search(rf'^{include[1]}="\$\(cd .*BASH_SOURCE.* && pwd -P\)"$', source, re.MULTILINE):
                            continue
                        # Parse each file separately so syntax in one cannot absorb another.
                        text = library.read_text()
                        callers += "\n"
                        offset, size = callers.count("\n"), len(callers.encode())
                        for extra in ast_nodes_text(self.root, text, "Bash", kinds):
                            for side in ("start", "end"):
                                extra["range"][side]["line"] += offset
                                extra["range"]["byteOffset"][side] += size
                            nodes.append(extra)
                        callers += text
                    contexts = self.shell_dispatch(callers, nodes)
            argv = [arg.strip('"') for arg in args.split()]
            calls = self.shell_positions(script, callers, nodes, line, contexts, module, workers)
            bindings = [self.shell_templates(script, source[:run.start()], argv, pos, inherited)
                        for pos, inherited in calls]
            self.shell_args[module] = ([set().union(*items) for items in zip(*bindings)] if bindings
                                       else self.shell_templates(script, source[:run.start()], argv))
            tree = ast.increment_lineno(ast.parse(body, filename=str(path)), line)
            self.visit(tree)
            for call in ast.walk(tree):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Subscript):
                    continue
                loader, member = call.func.value, call.func.slice
                if isinstance(loader, ast.Name):
                    loader = self.values.get((module, loader.id), [None])[-1]
                if (isinstance(loader, ast.Call) and ast.unparse(loader.func) == "runpy.run_path"
                        and isinstance(member, ast.Constant) and isinstance(member.value, str)):
                    for part in ast.walk(loader):
                        if isinstance(part, ast.Constant) and isinstance(part.value, str):
                            target = PurePosixPath(part.value)
                            if self.paths.get(target.stem) == self.root / part.value:
                                self.imports[module, ast.unparse(call.func)] = target.stem + "." + member.value

    def visit_FunctionDef(self, node):
        outer = self.scope
        self.scope += "." + node.name
        self.modules[self.scope] = self.modules[outer]
        if not isinstance(node, ast.ClassDef):
            self.functions[self.scope] = node
        elif any(ast.unparse(d).split("(")[0] == "dataclass" for d in node.decorator_list):
            self.records.add(self.scope)
        self.generic_visit(node)
        self.scope = outer

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Import(self, node):
        directory = self.paths[self.modules[self.scope]].parent
        if directory in self.caller_dirs:
            for alias in node.names:
                if alias.name.isidentifier() and (directory / (alias.name + ".py")).is_file():
                    self.imports[self.scope, alias.asname or alias.name] = alias.name

    def visit_ImportFrom(self, node):
        if node.level or (node.module or "").startswith("chronicle_ops"):
            for alias in node.names:
                name = (node.module + "." if node.module else "") + alias.name
                self.imports[self.scope, alias.asname or alias.name] = name.removeprefix("chronicle_ops.")

    def visit_Assign(self, node):
        def bind(target, value):
            if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
                for item, expr in zip(target.elts, value.elts):
                    bind(item, expr)
            elif isinstance(target, ast.Tuple):
                for i, item in enumerate(target.elts):
                    if isinstance(item, ast.Starred):
                        break
                    if isinstance(item, ast.Name):
                        field = ast.Subscript(value=value, slice=ast.Constant(value=i), ctx=ast.Load())
                        bind(item, ast.copy_location(field, value))
            elif isinstance(target, ast.Name):
                self.values.setdefault((self.scope, target.id), []).append(value)
            elif isinstance(target, ast.Attribute) and ast.unparse(target).startswith("self."):
                key = (self.scope.rpartition(".")[0], ast.unparse(target))
                if self.scope.endswith(".__init__"):
                    self.values.setdefault(key, []).append(value)
                elif key in self.values and isinstance(value, ast.Call):
                    initial = self.values[key][0]
                    if isinstance(initial, ast.Constant) and initial.value is None:
                        self.values.setdefault((self.scope, key[1]), []).append(value)
        for target in node.targets:
            bind(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if node.value is not None and isinstance(node.target, ast.Name):
            self.values.setdefault((self.scope, node.target.id), []).append(node.value)
        self.generic_visit(node)

    def visit_While(self, node):
        # A staging-directory retry loop may run zero times.
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                previous = self.values.get((self.scope, stmt.targets[0].id))
                if previous and isinstance(stmt.value, ast.BinOp) and isinstance(stmt.value.op, ast.Div):
                    self.alternatives[stmt.value] = previous[-1]
        self.generic_visit(node)

    def visit_For(self, node):
        rows = []
        if isinstance(node.target, ast.Name):
            self.values.setdefault((self.scope, node.target.id), []).append(node.iter)
            if isinstance(node.iter, (ast.Tuple, ast.List)) and self.literal_members(self.scope, node.iter):
                for ref in ast.walk(node):
                    if isinstance(ref, ast.Name) and ref.id == node.target.id:
                        self.iterators[ref] = node.iter
        elif isinstance(node.target, ast.Tuple) and isinstance(node.iter, (ast.Tuple, ast.List)):
            keys = [ast.unparse(v) for v in node.target.elts]
            rows = [dict(zip(keys, row.elts)) for row in node.iter.elts
                    if isinstance(row, ast.Tuple) and len(row.elts) == len(keys)]
            if len(rows) != len(node.iter.elts):
                rows = []
            if rows:
                for key in keys:
                    options = ast.copy_location(ast.Tuple(elts=[row[key] for row in rows], ctx=ast.Load()), node)
                    self.values.setdefault((self.scope, key), []).append(options)
                if len(keys) == 2:
                    # A directory and its glob patterns are one row, never a Cartesian product.
                    for loop in ast.walk(node):
                        if not isinstance(loop, ast.For) or not isinstance(loop.iter, ast.Call):
                            continue
                        glob = loop.iter
                        if ast.unparse(glob.func) != keys[0] + ".glob" or len(glob.args) != 1:
                            continue
                        pattern = ast.unparse(glob.args[0])
                        if pattern == keys[1] or any(isinstance(inner, ast.For) and ast.unparse(inner.iter) == keys[1]
                                                    and ast.unparse(inner.target) == pattern and loop in ast.walk(inner)
                                                    for inner in ast.walk(node)):
                            self.glob_rows[glob] = [(row[keys[0]], row[keys[1]]) for row in rows]
                    # Keep the flag beside its path as the caller forwards the pair.
                    pairs = {path.id: flag.value for row in rows
                             if isinstance(flag := row[keys[0]], ast.Constant) and isinstance(flag.value, bool)
                             and isinstance(path := row[keys[1]], ast.Name)}
                    if len(pairs) == len(rows):
                        for item in ast.walk(node):
                            if isinstance(item, ast.Name) and item.id == keys[0]:
                                self.paired[item] = pairs
                            if (isinstance(item, ast.Subscript) and isinstance(item.ctx, ast.Store)
                                    and ast.unparse(item.slice) == keys[0]):
                                self.by_key[self.scope, ast.unparse(item.value)] = pairs
        elif isinstance(node.target, ast.Tuple):
            columns = {v.id: (node.iter, i) for i, v in enumerate(node.target.elts) if isinstance(v, ast.Name)}
            # A selection saved by its flag and then consumed via mapping.items().
            keyed = None
            if isinstance(node.iter, ast.Call) and isinstance(node.iter.func, ast.Attribute) and node.iter.func.attr == "items":
                keyed = self.by_key.get((self.scope, ast.unparse(node.iter.func.value)))
            for stmt in node.body:
                for use in ast.walk(stmt):
                    if isinstance(use, ast.Name) and use.id in columns:
                        self.columns[use] = columns[use.id]
                        rows_expr, index = columns[use.id]
                        if (isinstance(rows_expr, ast.Call) and ast.unparse(rows_expr.func) == "zip"
                                and index < len(rows_expr.args) and isinstance(rows_expr.args[index], (ast.List, ast.Tuple))
                                and self.literal_members(self.scope, rows_expr.args[index])):
                            self.iterators[use] = rows_expr.args[index]
                        if keyed and columns[use.id][1] == 0:
                            self.paired[use] = keyed
        # A guarded read can depend on a different field of the same loop row.
        for branch in ast.walk(node):
            if not isinstance(branch, ast.If):
                continue
            test = branch.test
            terms = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]
            for term in terms:
                if not isinstance(term, ast.Compare) or len(term.ops) != 1 or not isinstance(term.ops[0], ast.Eq):
                    continue
                key, match = ast.unparse(term.left), term.comparators[0]
                if key == ast.unparse(node.target):
                    selected = {key: match}
                else:
                    matches = [row for row in rows if key in row and ast.unparse(row[key]) == ast.unparse(match)]
                    if len(matches) != 1 or not all(isinstance(row[key], ast.Constant) for row in rows):
                        continue
                    selected = matches[0]
                for stmt in branch.body:
                    for call in ast.walk(stmt):
                        if isinstance(call, ast.Call):
                            self.guards.setdefault(call, {}).update({(self.scope, k): v for k, v in selected.items()})
        self.generic_visit(node)

    def visit_If(self, node):
        for block, required in ((node.body, True), (node.orelse, False)):
            for stmt in block:
                for call in ast.walk(stmt):
                    if isinstance(call, ast.Call):
                        self.branches.setdefault(call, []).append((node.test, required))
        # A resumed operation can inherit its state directory instead of consulting settings.
        if isinstance(node.test, ast.Name) and node.orelse:
            yes, no = node.body[-1], node.orelse[-1]
            if (isinstance(yes, ast.Assign) and isinstance(no, ast.Assign)
                    and len(yes.targets) == len(no.targets) == 1 and isinstance(yes.targets[0], ast.Name)
                    and ast.unparse(yes.targets[0]) == ast.unparse(no.targets[0])
                    and any(isinstance(n, ast.Name) and n.id == node.test.id for n in ast.walk(yes.value))):
                self.alternatives[no.value] = yes.value
        terms = node.test.values if isinstance(node.test, ast.BoolOp) and isinstance(node.test.op, ast.And) else [node.test]
        for term in terms:
            if not (isinstance(term, ast.Compare) and len(term.ops) == 1 and isinstance(term.ops[0], ast.Eq)
                    and isinstance(term.left, ast.Subscript) and isinstance(term.comparators[0], ast.Constant)
                    and isinstance(term.comparators[0].value, str)):
                continue
            selector = ast.unparse(term.left)
            if selector == "sys.argv[1]" or re.fullmatch(r"\w+\[0\]", selector):
                for body, switch in ((node.body, term.comparators[0].value), (node.orelse, "")):
                    for stmt in body:
                        for item in ast.walk(stmt):
                            if ((isinstance(item, ast.Call) and selector == "sys.argv[1]")
                                    or (isinstance(item, ast.Subscript)
                                        and ast.unparse(item.value) == ast.unparse(term.left.value))):
                                self.switches[item] = switch
        if len(node.body) == 1 and not node.orelse and isinstance(node.body[0], ast.Assign):
            assign = node.body[0]
            left = assign.targets[0]
            if (isinstance(left, ast.Tuple) and len(left.elts) == 2 and isinstance(assign.value, ast.Tuple)
                    and list(map(ast.unparse, left.elts)) == list(map(ast.unparse, reversed(assign.value.elts)))):
                self.swaps[self.scope, *map(ast.unparse, left.elts)] = node
                return
        self.generic_visit(node)

    def visit_DictComp(self, node):
        for loop in node.generators:
            if isinstance(loop.target, ast.Name):
                for item in ast.walk(node):
                    if isinstance(item, ast.Name) and item.id == loop.target.id:
                        self.iterators[item] = loop.iter
        self.generic_visit(node)

    visit_ListComp = visit_SetComp = visit_GeneratorExp = visit_DictComp

    def visit_With(self, node):
        for item in node.items:
            if (isinstance(item.optional_vars, ast.Name) and isinstance(item.context_expr, ast.Call)
                    and isinstance(item.context_expr.func, ast.Attribute) and ast.unparse(item.context_expr.func) in ("tempfile.NamedTemporaryFile", "tempfile.TemporaryDirectory")):
                attr = ".name" if item.context_expr.func.attr == "NamedTemporaryFile" else ""
                self.values.setdefault((self.scope, item.optional_vars.id + attr), []).append(item.context_expr)
            elif isinstance(item.optional_vars, ast.Name) and isinstance(item.context_expr, ast.Call):
                self.yielded[self.scope, item.optional_vars.id] = item.context_expr
            if isinstance(item.optional_vars, ast.Tuple) and isinstance(item.context_expr, ast.Call):
                for index, var in enumerate(item.optional_vars.elts):
                    self.contexts[self.scope, ast.unparse(var)] = (item.context_expr, index)
        self.generic_visit(node)

    def visit_Call(self, node):
        self.calls.append((self.scope, node))
        if isinstance(node.func, ast.Attribute) and node.func.attr == "append" and len(node.args) == 1:
            self.appended.setdefault((self.scope, ast.unparse(node.func.value)), []).append(node.args[0])
        self.generic_visit(node)

    def symbol(self, scope, expr):
        name = ast.unparse(expr)
        if (scope, name) in self.imports:
            return self.imports[scope, name]
        first, dot, rest = name.partition(".")
        if first == "self":
            return scope.rpartition(".")[0] + dot + rest
        module = self.modules[scope]
        for outer in (scope, scope.rpartition(".")[0]):
            if (local := outer + "." + name) in self.functions:
                return local
        for context in (scope, module):
            if alias := self.imports.get((context, first)):
                return alias + dot + rest
        return module + "." + name

    def bindings(self, name, call):
        args = self.functions[name].args
        params = [arg.arg for arg in args.posonlyargs + args.args if arg.arg != "self"]
        return dict(zip(params, call.args)) | {kw.arg: kw.value for kw in call.keywords if kw.arg}

    def allowed_path(self, scope, node, expr, path, chain):
        """Reject only a branch contradicted by a literal on this particular call chain."""
        def literal(owner, arg):
            if isinstance(arg, ast.Constant):
                return arg.value
            if isinstance(arg, ast.Name):
                if arg in self.paired and path.startswith("{"):
                    return self.paired[arg].get(root)
                if any(v.lineno < arg.lineno for v in self.values.get((owner, arg.id), ())):
                    return None
                return known.get(arg.id)
            if isinstance(arg, ast.UnaryOp) and isinstance(arg.op, ast.Not):
                value = literal(owner, arg.operand)
                return not value if isinstance(value, bool) else None
            if isinstance(arg, ast.BoolOp) and isinstance(arg.op, ast.And):
                terms = [literal(owner, term) for term in arg.values]
                return False if False in terms else True if all(t is True for t in terms) else None
            if isinstance(arg, ast.Compare) and len(arg.ops) == 1 and isinstance(arg.ops[0], ast.Eq):
                left, right = literal(owner, arg.left), literal(owner, arg.comparators[0])
                return left == right if left is not None and right is not None else None
            if isinstance(arg, ast.Call) and ast.unparse(arg.func) == "dict":
                return {k.arg: literal(owner, k.value) for k in arg.keywords if k.arg}
            if isinstance(arg, ast.Call) and self.symbol(owner, arg.func) == "envfile.value" and len(arg.args) >= 2:
                settings = literal(owner, arg.args[0])
                if isinstance(settings, dict) and isinstance(arg.args[1], ast.Constant):
                    return settings.get(arg.args[1].value)
            return None

        conditions = self.branches.get(node, [])
        if not chain or not (conditions or isinstance(expr, ast.Name)):
            return True
        known: dict = {}
        root = path.partition("/")[0].strip("{}")
        for i in reversed(range(len(chain))):
            caller, call = chain[i]
            callee = chain[i - 1][0] if i else scope
            if callee not in self.functions:
                return True
            known = {key: literal(caller, value) for key, value in self.bindings(callee, call).items()}
        if any(literal(scope, test) is (not required) for test, required in conditions):
            return False
        # An early return in the same block excludes subsequent operations.
        if conditions and any(isinstance(v, bool) for v in known.values()):
            for stmt in ast.walk(self.functions[scope]):
                body = getattr(stmt, "body", ())
                if (isinstance(body, list) and node in (n for s in body for n in ast.walk(s))
                        and any(isinstance(s, ast.If) and s.end_lineno < node.lineno
                                and isinstance(s.body[-1], ast.Return) and literal(scope, s.test) is True for s in body)):
                    return False
        # A path helper may select its last component from the same flag.
        choices = self.values.get((scope, expr.id), []) if isinstance(expr, ast.Name) else []
        if len(choices) != 1 or not isinstance(choices[0], ast.Call):
            return True
        call = choices[0]
        fn = self.symbol(scope, call.func)
        if fn not in self.functions or len(self.functions[fn].body) != 1:
            return True
        stmt = self.functions[fn].body[0]
        if (isinstance(stmt, ast.Return) and isinstance(stmt.value, ast.BinOp)
                and isinstance(stmt.value.op, ast.Div) and isinstance(stmt.value.right, ast.IfExp)):
            select = stmt.value.right
            known = {key: literal(scope, arg) for key, arg in self.bindings(fn, call).items()}
            mode = literal(fn, select.test)
            if isinstance(mode, bool):
                leaf = literal(fn, select.body if mode else select.orelse)
                if isinstance(leaf, str) and "/" not in leaf:
                    return path.endswith("/" + leaf)
        return True

    def field_paths(self, scope, expr, fields, seen):
        """Resolve a field through assignments, factory returns and their actual arguments."""
        if expr in seen or len(seen) > 22:
            return {"{dynamic}"}
        if not fields:
            return self.paths_for(scope, expr, seen)

        def follow(node, owner=scope, rest=fields):
            return self.field_paths(owner, node, rest, (*seen, expr))

        if isinstance(expr, ast.Attribute):
            return follow(expr.value, rest=(expr.attr, *fields))
        if isinstance(expr, ast.Name):
            if call := self.yielded.get((scope, expr.id)):
                fn = self.symbol(scope, call.func)
                if fn in self.functions and call.lineno < expr.lineno:
                    items = [n.value for n in ast.walk(self.functions[fn]) if isinstance(n, ast.Yield)]
                    if len(items) == 1:
                        return self.expand(follow(items[0], fn), self.bindings(fn, call), lambda a: follow(a, rest=()))
            for value in reversed(self.values.get((scope, expr.id), [])):
                if value.lineno < expr.lineno:
                    return follow(value)
            callers = self.callers.get(scope, ())
            if callers and any(a.arg == expr.id for a in self.functions[scope].args.args):
                return {path for parent, call in callers
                        for path in follow(self.bindings(scope, call).get(expr.id), parent)}
        if (isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Call)
                and isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, int)):
            producer = self.symbol(scope, expr.value.func)
            if producer in self.functions:
                body = self.functions[producer]
                if not any(isinstance(n, (ast.For, ast.While, ast.YieldFrom)) for n in ast.walk(body)):
                    items = [n.value for n in ast.walk(body) if isinstance(n, ast.Yield)]
                    if 0 <= expr.slice.value < len(items):
                        # A conditional yield may be absent. Keep every possible item at this position.
                        return {p for item in items[expr.slice.value:] for p in follow(item, producer)}
        if isinstance(expr, ast.IfExp):
            return {p for branch in (expr.body, expr.orelse)
                    if not (isinstance(branch, ast.Constant) and branch.value is None)
                    for p in follow(branch)}
        if isinstance(expr, ast.Call):
            name = self.symbol(scope, expr.func)
            if name in self.records:
                return {p for kw in expr.keywords if kw.arg == fields[0] for p in follow(kw.value, rest=fields[1:])} or {"{dynamic}"}
            # Iteration over a record method that returns a tuple of its fields.
            if isinstance(expr.func, ast.Attribute) and scope in self.functions:
                base = expr.func.value
                for arg in self.functions[scope].args.args:
                    if arg.arg != ast.unparse(base) or not arg.annotation:
                        continue
                    method = self.symbol(scope, arg.annotation) + "." + expr.func.attr
                    if method in self.functions:
                        def members(value, depth=0, method=method):
                            if depth > 6:
                                return {"{dynamic}"}
                            if isinstance(value, ast.Tuple):
                                return {p for v in value.elts for p in members(v, depth + 1)}
                            if isinstance(value, ast.Starred):
                                return members(value.value, depth + 1)
                            if isinstance(value, ast.IfExp):
                                return members(value.body, depth + 1) | members(value.orelse, depth + 1)
                            if isinstance(value, ast.Attribute) and ast.unparse(value.value) == "self":
                                return follow(base, rest=(value.attr, *fields))
                            if isinstance(value, ast.Name) and len(v := self.values.get((method, value.id), [])) == 1:
                                return members(v[0], depth + 1)
                            return {"{dynamic}"}
                        return {p for n in self.functions[method].body if isinstance(n, ast.Return) for p in members(n.value)}
            init = name + ".__init__"
            if init in self.functions:
                values = self.values.get((name, "self." + fields[0]), [])
                if len(values) != 1:
                    return {"{dynamic}"}
                paths = follow(values[0], init, fields[1:])
                name = init
            elif name in self.functions:
                returns = [n.value for n in self.functions[name].body if isinstance(n, ast.Return)]
                if len(returns) != 1:
                    return {"{dynamic}"}
                paths = follow(returns[0], name)
            else:
                return {"{dynamic}"}
            return self.expand(paths, self.bindings(name, expr), lambda arg: follow(arg, rest=()))
        return {"{dynamic}"}

    def column_paths(self, scope, rows, index, seen):
        """Trace the same tuple field through a loop over yielded or appended rows."""
        if rows in seen or len(seen) >= 16:
            return set()
        trail = (*seen, rows)
        if isinstance(rows, ast.Name):
            key = scope, rows.id
            values = [v for v in self.values.get(key, ()) if v.lineno < rows.lineno]
            if not values:
                return set()
            last = values[-1]
            if isinstance(last, ast.List) and not last.elts:
                return {p for item in self.appended.get(key, ()) if last.lineno < item.lineno < rows.lineno
                        and isinstance(item, ast.Tuple) and index < len(item.elts)
                        if not (isinstance(item.elts[index], ast.Constant) and item.elts[index].value is None)
                        for p in self.paths_for(scope, item.elts[index], trail)}
            return self.column_paths(scope, last, index, trail)
        if not isinstance(rows, ast.Call):
            return set()
        if ast.unparse(rows.func) in ("os.walk", "os.fwalk") and rows.args:
            if index == 0:
                return {p + "/**" for p in self.paths_for(scope, rows.args[0], trail)}
            if index in (1, 2):
                return {"{directory}" if index == 1 else "{filename}"}
        if (index == 0 and isinstance(rows.func, ast.Attribute) and rows.func.attr == "items"
                and isinstance(rows.func.value, ast.Name) and scope in self.functions
                and any(a.arg == rows.func.value.id for a in self.functions[scope].args.args)):
            return {"{keys:" + rows.func.value.id + "}"}
        method = self.symbol(scope, rows.func)
        if method not in self.functions:
            return set()
        paths = set()
        fn = self.functions[method]
        for stmt in fn.body:
            if isinstance(stmt, ast.Return):
                paths.update(self.column_paths(method, stmt.value, index, trail))
        for n in ast.walk(fn):
            if isinstance(n, ast.Yield) and isinstance(n.value, ast.Tuple) and index < len(n.value.elts):
                paths.update(p for p in self.paths_for(method, n.value.elts[index], trail)
                             if not re.fullmatch(r"\{\w+\}\[\d+\]", p))
        return self.expand(paths, self.bindings(method, rows), lambda v: self.paths_for(scope, v, trail))

    def paths_for(self, scope, expr, seen=()):
        # Only evaluate path syntax. Never read an environment variable or interpolate data.
        if expr in seen or len(seen) >= 16:
            return {"{dynamic}"}
        def resolve(node, owner=scope):
            return self.paths_for(owner, node, (*seen, expr))

        if expr in self.columns:
            rows, index = self.columns[expr]
            column = self.column_paths(scope, rows, index, seen)
            if column:
                return column
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Slice):
            if isinstance(expr.value, ast.Name):
                seq = scope, expr.value.id
                if seq in self.appended:
                    return {p for a in self.appended[seq] if a.lineno < expr.lineno for p in resolve(a)}
            if ast.unparse(expr.value) == "sys.argv":
                return {"{argv}"}
            if isinstance(expr.value, ast.Name) and isinstance(expr.slice.lower, ast.Name):
                return {"{" + ast.unparse(expr) + "}"}
        if (isinstance(expr, ast.Constant) and isinstance(expr.value, str)
                and re.fullmatch(r"[\w .+/@:*-]{1,180}", expr.value)):
            return {expr.value}
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return {p for v in expr.elts for p in resolve(v.value if isinstance(v, ast.Starred) else v)}
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Name):
            mapping_base: ast.expr = expr
            selectors = []
            while isinstance(mapping_base, ast.Subscript) and isinstance(mapping_base.slice, ast.Name):
                selectors.append(mapping_base.slice.id)
                mapping_base = mapping_base.value
            if isinstance(mapping_base, ast.Name):
                for mapping in reversed(self.values.get((scope, mapping_base.id), ())):
                    if mapping.lineno >= expr.lineno:
                        continue
                    for selector in reversed(selectors):
                        if not isinstance(mapping, ast.DictComp) or ast.unparse(mapping.key) != selector:
                            break
                        mapping = mapping.value
                    else:
                        return resolve(mapping)
                    break
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant) and isinstance(expr.slice.value, int):
            value, index = expr.value, expr.slice.value
            if scope in self.shell_args:
                vector = value
                if (isinstance(vector, ast.Call) and ast.unparse(vector.func) == "map" and len(vector.args) == 2
                        and ast.unparse(vector.args[0]) == "Path"):
                    vector = vector.args[1]
                if (isinstance(vector, ast.Subscript) and ast.unparse(vector.value) == "sys.argv"
                        and isinstance(vector.slice, ast.Slice) and vector.slice.step is None
                        and isinstance(vector.slice.lower, ast.Constant) and isinstance(vector.slice.lower.value, int)):
                    index += vector.slice.lower.value
                    value = vector.value
            if ast.unparse(value) == "sys.argv":
                if 0 < index <= len(self.shell_args.get(scope, [])):
                    return self.shell_args[scope][index - 1].copy()
                switch = self.switches.get(expr)
                return {f"{{argv[{index}]" + ("@" + switch if switch else "") + "}"}
            if isinstance(value, ast.Call) and ast.unparse(value.func) == "tempfile.mkstemp" and index == 1:
                return resolve(value)
            if isinstance(value, ast.Name) and any(isinstance(v, ast.IfExp) and any(
                    ast.unparse(x) == "sys.argv" for x in ast.walk(v) if isinstance(x, ast.Attribute))
                    for v in self.values.get((scope, value.id), [])):
                return {f"{{{value.id}[{index}]}}"}
            # Don't expand every command-line switch as a possible file.
            if (isinstance(value, ast.Name) and scope in self.functions
                    and any(a.arg == value.id for a in self.functions[scope].args.args)
                    and any(isinstance(c, ast.Call) and ast.unparse(c.func) == "len" and c.args
                            and ast.unparse(c.args[0]) == value.id for c in ast.walk(self.functions[scope]))):
                switch = self.switches.get(expr)
                return {"{" + f"{value.id}[{index}]" + ("@" + switch if switch else "") + "}"}
            if isinstance(value, ast.Call):
                owner = self.symbol(scope, value.func)
                if owner in self.functions:
                    fields = [n.value for n in self.functions[owner].body if isinstance(n, ast.Return)]
                    if len(fields) == 1 and isinstance(fields[0], ast.Tuple) and 0 <= index < len(fields[0].elts):
                        item_name = ast.unparse(fields[0].elts[index])
                        if members := self.selected_files(owner, item_name):
                            return members
                        for loop in self.functions[owner].body:
                            if (isinstance(loop, ast.For) and isinstance(loop.target, ast.Name) and isinstance(loop.iter, ast.Call)
                                    and isinstance(loop.iter.func, ast.Attribute) and loop.iter.func.attr == "split"
                                    and any(isinstance(n, ast.Name) and n.id == loop.target.id
                                            for n in self.appended.get((owner, item_name), []) if n in ast.walk(loop))):
                                settings = {p for p in resolve(loop.iter.func.value, owner) if re.fullmatch(r"\{\w+\.[A-Z_]+\}", p)}
                                if settings:
                                    return {"{setting:" + p.split(".")[1] for p in settings}
            if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Slice) and (
                    isinstance(value.value, ast.Name) and isinstance(value.slice.lower, ast.Name)):
                # An optional leading switch changes the positional offset.
                args = self.values.get((scope, value.value.id), [])
                flags = self.values.get((scope, value.slice.lower.id), [])
                if (scope in self.module_args and len(args) == len(flags) == 1 and ast.unparse(args[0]) == "sys.argv[1:]"
                        and isinstance(flags[0], ast.Compare) and ast.unparse(flags[0].left) == value.value.id + "[:1]"
                        and len(flags[0].ops) == 1 and isinstance(flags[0].ops[0], ast.Eq)):
                    flag = flags[0].comparators[0]
                    if isinstance(flag, ast.List) and len(flag.elts) == 1 and isinstance(flag.elts[0], ast.Constant):
                        arguments = {path for argv in self.module_args[scope]
                                     if len(row := argv[int(argv[0] == {flag.elts[0].value}):]) > index
                                     for path in row[index]}
                        if arguments:
                            return arguments
            return {p + f"[{index}]" for p in resolve(value) if p.startswith("{")} or {"{dynamic}"}
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant):
            key = expr.slice.value
            base = ast.unparse(expr.value).removeprefix("self.")
            if isinstance(key, str) and re.fullmatch(r"[a-zA-Z_]\w*", key) and base.isidentifier():
                return {"{" + base + "." + key + "}"}
        if isinstance(expr, ast.Subscript) and ast.unparse(expr.value) == "os.environ":
            return {"$" + key for key in resolve(expr.slice) if re.fullmatch(r"[A-Z_][A-Z_0-9]*", key)} or {"{environment}"}
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or):
            if (len(expr.values) == 2 and all(isinstance(v, ast.Name) for v in expr.values) and scope in self.functions
                    and all(ast.unparse(v) in {a.arg for a in self.functions[scope].args.kwonlyargs +
                                             self.functions[scope].args.args} for v in expr.values)):
                return {"{or:" + "|".join(map(ast.unparse, expr.values)) + "}"}
            return {p for value in expr.values for p in resolve(value) if p} or {"{dynamic}"}
        if isinstance(expr, ast.ListComp):
            return resolve(expr.elt)
        if isinstance(expr, ast.IfExp):
            # name[:-len(suffix)] if name.endswith(suffix) else name
            test = expr.test
            if (isinstance(test, ast.Call) and isinstance(test.func, ast.Attribute)
                    and test.func.attr == "endswith" and len(test.args) == 1 and not test.keywords
                    and isinstance(test.args[0], ast.Constant) and isinstance(test.args[0].value, str)
                    and re.fullmatch(r"[\w.-]+", test.args[0].value)
                    and isinstance(expr.orelse, ast.Name) and ast.unparse(test.func.value) == expr.orelse.id
                    and ast.unparse(expr.body) == f"{expr.orelse.id}[:-len({ast.unparse(test.args[0])})]"):
                suffix = test.args[0].value
                return {p[:-1] + "%" + suffix + "}" if re.fullmatch(r"\{\w+\.name\}", p)
                        else p.removesuffix(suffix) for p in resolve(expr.orelse)}
            return resolve(expr.body) | resolve(expr.orelse)
        if isinstance(expr, ast.JoinedStr):
            result = {""}
            for v in expr.values:
                if isinstance(v, ast.Constant):
                    parts = {str(v.value)}
                elif isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name):
                    parts = {"{" + v.value.id + "}"}
                    if v.value.id.isupper() or v.value in self.iterators:
                        parts = resolve(v.value)
                    elif (scope, v.value.id) in self.values:
                        candidates = resolve(v.value)
                        if candidates and all(".name%" in p for p in candidates):
                            parts = candidates
                elif isinstance(v, ast.FormattedValue):
                    parts = resolve(v.value)
                else:
                    parts = {"{dynamic}"}
                result = {a + b for a in result for b in parts}
            return result
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Div, ast.Add)):
            if isinstance(expr.op, ast.Add) and isinstance(expr.left, ast.Name) and expr.left in self.columns:
                rows, index = self.columns[expr.left]
                if index == 1 and isinstance(rows, ast.Call) and ast.unparse(rows.func) in ("os.walk", "os.fwalk"):
                    return resolve(expr.left) | resolve(expr.right)
            sep = "/" if isinstance(expr.op, ast.Div) else ""
            return {a + sep + b for a in resolve(expr.left) for b in resolve(expr.right)}
        if isinstance(expr, ast.Call):
            fn = ast.unparse(expr.func)
            if fn in ("os.getpid", "time.time_ns", "uuid.uuid4") or fn.endswith(".strftime"):
                return {"{" + fn.rpartition(".")[2].removeprefix("get") + "}"}
            if fn in ("tempfile.mkstemp", "tempfile.NamedTemporaryFile", "tempfile.TemporaryDirectory"):
                options = {kw.arg: resolve(kw.value) for kw in expr.keywords}
                return {d + "/" + a + "{temporary}" + b for d in options.get("dir", {"{tempdir}"})
                        for a in options.get("prefix", {"{prefix}"}) for b in options.get("suffix", {""})}
            if (isinstance(expr.func, ast.Attribute) and expr.func.attr == "format"
                    and isinstance(expr.func.value, ast.Constant) and isinstance(expr.func.value.value, str)):
                pieces = expr.func.value.value.split("{}")
                if len(pieces) == len(expr.args) + 1 and all(re.fullmatch(r"[\w .+/@:*-]*", p) for p in pieces):
                    result = {pieces[0]}
                    for arg, suffix in zip(expr.args, pieces[1:]):
                        result = {a + b + suffix for a in result for b in resolve(arg)}
                    return result
            if fn in ("Path", "PurePosixPath", "str") and expr.args:
                result = resolve(expr.args[0])
                for arg in expr.args[1:]:
                    result = {a + "/" + b for a in result for b in resolve(arg)}
                return result
            if (self.symbol(scope, expr.func) == "envfile.value" and len(expr.args) >= 2
                    and isinstance(expr.args[1], ast.Constant) and isinstance(expr.args[1].value, str)
                    and re.fullmatch("[A-Z_][A-Z_0-9]*", expr.args[1].value)):
                fallback = resolve(expr.args[2]) if len(expr.args) > 2 else set()
                return {"{setting:" + expr.args[1].value + "}"} | fallback
            if (isinstance(expr.func, ast.Attribute) and expr.func.attr == "get" and expr.args
                    and isinstance(expr.args[0], ast.Constant) and isinstance(expr.args[0].value, str)
                    and re.fullmatch(r"\w+", expr.args[0].value) and fn != "os.environ.get"
                    and re.fullmatch(r"(?:self\.)?\w+", ast.unparse(expr.func.value))):
                key = ast.unparse(expr.func.value).removeprefix("self.") + "." + expr.args[0].value
                return {"{" + key + "}"} | (resolve(expr.args[1]) if len(expr.args) > 1 else set())
            if fn in ("os.environ.get", "os.environ.pop", "os.getenv") and expr.args:
                fallback = resolve(expr.args[1]) if len(expr.args) > 1 and ast.unparse(expr.args[1]) != "None" else set()
                keys = resolve(expr.args[0])
                if scope in self.shell_args:
                    for key in keys:
                        fallback.update(self.script_env.get((self.paths[scope].name, key), ()))
                return {"{environment:" + key + "}" for key in keys} | fallback
            if fn in ("Path.cwd", "Path.home"):
                return {"." if fn == "Path.cwd" else "$home"}
            if fn in ("sorted", "list", "set", "tuple") and expr.args:
                return resolve(expr.args[0])
            if isinstance(expr.func, ast.Attribute):
                if expr.func.attr == "joinpath":
                    result = resolve(expr.func.value)
                    for part in expr.args:
                        if isinstance(part, ast.Starred) and isinstance(part.value, ast.Name):
                            part = part.value
                        if isinstance(part, ast.Starred) and isinstance(part.value, ast.Attribute) and part.value.attr == "parts":
                            part = part.value.value
                        result = {a + "/" + b for a in result for b in resolve(part)}
                    return result
                if expr.func.attr == "removeprefix" and expr.args and isinstance(expr.args[0], ast.Constant):
                    prefix = expr.args[0].value
                    if isinstance(prefix, str):
                        return {a[:-1] + "#" + prefix + "}" if re.fullmatch(r"\{\w+\.\w+\}", a)
                                and re.fullmatch(r"[\w.-]+", prefix) else a.removeprefix(prefix)
                                for a in resolve(expr.func.value)}
                if expr.func.attr == "get" and expr.args and isinstance(expr.args[0], ast.Name):
                    mapping_key = expr.args[0]
                    iterator = self.iterators.get(mapping_key)
                    if iterator is not None:
                        members = self.literal_members(scope, iterator)
                        if members and all(re.fullmatch(r"[\w.-]+", item) for item in members):
                            # The mapping keys are fixed, but their path values come from the manifest.
                            return {f"{{mapping:{mapping_key.id}={item}}}" for item in members}
                    return {"{mapping:" + mapping_key.id + "}"}
                if expr.func.attr == "iterdir":
                    return {a + "/*" for a in resolve(expr.func.value)}
                if expr in self.glob_rows:
                    return {d + "/" + p for base, patterns in self.glob_rows[expr]
                            for d in resolve(base) for p in resolve(patterns)}
                if expr.func.attr in ("glob", "rglob") and expr.args:
                    sep = "/**/" if expr.func.attr == "rglob" else "/"
                    return {a + sep + b for a in resolve(expr.func.value) for b in resolve(expr.args[0])}
                if expr.func.attr in ("resolve", "absolute"):
                    return resolve(expr.func.value)
                if expr.func.attr == "with_suffix" and expr.args:
                    new = expr.args[0]
                    if (isinstance(new, ast.BinOp) and isinstance(new.op, ast.Add)
                            and ast.unparse(new.left) == ast.unparse(expr.func.value) + ".suffix"):
                        return {a + b for a in resolve(expr.func.value) for b in resolve(new.right)}
                if expr.func.attr == "with_name" and expr.args:
                    new = expr.args[0]
                    if (isinstance(new, ast.BinOp) and isinstance(new.op, ast.Add)
                            and ast.unparse(new.left) == ast.unparse(expr.func.value) + ".name"):
                        return {a + b for a in resolve(expr.func.value) for b in resolve(new.right)}
                    return {a.rpartition("/")[0] + ("/" if "/" in a else "") + b
                            for a in resolve(expr.func.value) for b in resolve(expr.args[0])}
            name = self.symbol(scope, expr.func)
            if name in self.functions:
                returns = [n.value for n in self.functions[name].body if isinstance(n, ast.Return)]
                if len(returns) == 1:
                    if isinstance(returns[0], ast.Name) and (members := self.selected_files(name, returns[0].id)):
                        return members
                    patterns = resolve(returns[0], name)
                    bound = self.bindings(name, expr)
                    # An omitted empty glob prefix selects every matching file.
                    if not any(isinstance(a, ast.Starred) for a in expr.args) and all(kw.arg for kw in expr.keywords):
                        argspec = self.functions[name].args
                        for param, default in zip(reversed(argspec.args), reversed(argspec.defaults)):
                            if param.arg not in bound and isinstance(default, ast.Constant) and default.value == "":
                                patterns = {p.replace("{" + param.arg + "}*", "*") for p in patterns}
                    return self.expand(patterns, bound, resolve)
                if not returns and any(isinstance(n, ast.While) and isinstance(n.test, ast.Constant)
                                       and n.test.value is True for n in self.functions[name].body):
                    return {"{result:" + name + "}"}
        if isinstance(expr, ast.Attribute) and (scope, ast.unparse(expr)) in self.values and expr.attr == "name":
            return {p for c in self.values[scope, ast.unparse(expr)] for p in resolve(c)}
        if (isinstance(expr, ast.Attribute) and not ast.unparse(expr).startswith("self.")
                and (isinstance(expr.value, ast.Attribute) or (scope, ast.unparse(expr.value)) in self.values
                     or (isinstance(expr.value, ast.Name) and scope in self.callers))):
            paths = self.field_paths(scope, expr.value, (expr.attr,), (*seen, expr))
            if paths and paths != {"{dynamic}"}:
                return paths
        if isinstance(expr, ast.Attribute) and expr.attr == "stem":
            return {PurePosixPath(a).stem for a in resolve(expr.value)}
        if isinstance(expr, ast.Attribute) and ast.unparse(expr) == "uuid.uuid4().hex":
            return {"{uuid}"}
        if isinstance(expr, ast.Attribute) and expr.attr == "name":
            return {a.rsplit("/", 1)[-1] if "/" in a else a[:-1] + ".name}" if re.fullmatch(r"\{(?:setting:)?\w+\}", a)
                    else a if a and "{" not in a else "{dynamic}" for a in resolve(expr.value)}
        if (isinstance(expr, ast.Attribute) and expr.attr == "parent"
                and (scope.rpartition(".")[0], ast.unparse(expr)) not in self.values):
            return {a.rpartition("/")[0] if "/" in a and not a.endswith("/..") else a + "/.."
                    for a in resolve(expr.value)}
        if expr in self.iterators:
            return resolve(self.iterators[expr])
        if isinstance(expr, (ast.Name, ast.Attribute)):
            name = ast.unparse(expr)
            if (scope, name) in self.active:
                return resolve(self.active[scope, name])
            if binding := self.contexts.get((scope, name)):
                call, index = binding
                function = self.symbol(scope, call.func)
                if call.lineno < expr.lineno and function in self.functions and call not in seen:
                    items = [n.value.elts[index] for n in ast.walk(self.functions[function]) if isinstance(n, ast.Yield)
                             and isinstance(n.value, ast.Tuple) and index < len(n.value.elts)]
                    if len(items) == 1:
                        return self.expand(resolve(items[0], function), self.bindings(function, call), resolve)
            if name == "__file__":
                return {"$operator/" + scope.split(".")[0] + ".py"}
            module, _, symbol = self.symbol(scope, expr).rpartition(".")
            for owner, key in ((scope, name), (scope.rpartition(".")[0], name), (module, symbol)):
                if owner != scope and scope in self.functions:
                    args = self.functions[scope].args
                    if name in {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}:
                        break
                for value in reversed(self.values.get((owner, key), [])):
                    if owner != scope or value.lineno < expr.lineno:
                        if owner != scope and name.startswith("self.") and isinstance(value, ast.Constant) and value.value is None:
                            writes = [(o, v) for (o, k), values in self.values.items()
                                      if k == name and o.rpartition(".")[0] == owner for v in values]
                            if writes:
                                return {p for o, v in writes for p in resolve(v, o)}
                        paths = resolve(value, owner)
                        if value in self.alternatives:
                            paths |= resolve(self.alternatives[value], owner)
                        if paths != {"{dynamic}"}:
                            return paths
                        break
            if re.fullmatch(r"(?:self\.)?\w+", name):
                return {"{" + name.removeprefix("self.") + "}"}
            if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and scope in self.functions:
                bindings = self.values.get((scope, expr.value.id), ())
                if (expr.value.id in {a.arg for a in self.functions[scope].args.args} or
                        any(isinstance(b, ast.Call) and ast.unparse(b.func).endswith(".parse_args") for b in bindings)):
                    return {"{" + name + "}"}
        return {"{dynamic}"}

    @staticmethod
    def expand(paths, args, resolve):
        # Bind simultaneously. A caller may swap two arguments with the same names.
        for key in args:
            if any("{" + key + ".name%" in p for p in paths):
                pattern = r"\{" + re.escape(key) + r"\.name%([\w.-]+)\}"
                def bind_stem(pattern, path, value):
                    def replace(match):
                        if re.fullmatch(r"\{\w+(?:\.\w+)*\}", value):
                            return value[:-1] + ".name%" + match[1] + "}"
                        return value.split("/")[-1].removesuffix(match[1])
                    return re.sub(pattern, replace, path)

                paths = {bind_stem(pattern, p, val) for p in paths for val in resolve(args[key])}
            for field in (key, key + ".name"):
                paths = {p.replace("{" + field + "}", "\0" + field + "\0") for p in paths}
        for key, arg in args.items():
            token = "\0" + key + "\0"
            basename = "\0" + key + ".name\0"
            if any(token in path or basename in path for path in paths):
                bound = set()
                for val in resolve(arg):
                    leaf = val.split("/")[-1]
                    if re.fullmatch(r"\{\w+\}", val):
                        leaf = val[:-1] + ".name}"
                    for path in paths:
                        if "/" in val and val.split("/")[-1] not in ("..", "."):
                            parent = val.rsplit("/", 1)[0]
                            path = path.replace(token + "/../", parent + "/")
                            if path.endswith(token + "/.."):
                                path = path.removesuffix(token + "/..") + parent
                        bound.add(path.replace(token, val).replace(basename, leaf))
                paths = bound
        return paths

    def literal_members(self, scope, node, seen=()):
        """A set is closed only when all its members come from source literals."""
        if node in seen:
            return None
        if isinstance(node, ast.Name):
            if scope in self.functions:
                args = self.functions[scope].args
                if (scope, node.id) in self.values or any(a.arg == node.id for a in ast.walk(args) if isinstance(a, ast.arg)):
                    return None
            module, _, name = self.symbol(scope, node).rpartition(".")
            values = self.values.get((module, name), [])
            if len(values) == 1:
                return self.literal_members(module, values[0], (*seen, node))
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "frozenset" and len(node.args) == 1:
            return self.literal_members(scope, node.args[0], (*seen, node))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            left = self.literal_members(scope, node.left, (*seen, node))
            right = self.literal_members(scope, node.right, (*seen, node))
            return left | right if left is not None and right is not None else None
        if isinstance(node, (ast.Set, ast.Tuple, ast.List, ast.Dict)):
            members = set()
            for v in node.keys if isinstance(node, ast.Dict) else node.elts:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    members.add(v.value)
                elif isinstance(v, ast.Starred) and (nested := self.literal_members(scope, v.value, (*seen, node))) is not None:
                    members.update(nested)
                else:
                    return None
            return members
        return None

    def selected_files(self, scope, name):
        """Collect permitted names for a list built from a guarded configuration selection."""
        items = self.appended.get((scope, name), [])
        if not items or scope not in self.functions:
            return set()
        for branch in ast.walk(self.functions[scope]):
            if not isinstance(branch, ast.If):
                continue
            for test in ast.walk(branch.test):
                if not (isinstance(test, ast.Compare) and len(test.ops) == 1
                        and isinstance(test.ops[0], (ast.In, ast.NotIn)) and isinstance(test.left, ast.Name)):
                    continue
                arm = branch.body if isinstance(test.ops[0], ast.In) else branch.orelse
                if not arm or not all(isinstance(v, ast.Name) and v.id == test.left.id and
                                      arm[0].lineno <= v.lineno <= (arm[-1].end_lineno or arm[-1].lineno) for v in items):
                    continue
                members = self.literal_members(scope, test.comparators[0])
                if not members or not all(re.fullmatch(r"[\w./-]+\.ya?ml", m) for m in members):
                    continue
                guards = (branch.test.values if isinstance(branch.test, ast.BoolOp)
                          and isinstance(branch.test.op, ast.And) else [branch.test])
                if test in guards:
                    return members
                # An OR guard can also admit operator-provided files.
                if any(isinstance(g, ast.BoolOp) and isinstance(g.op, ast.Or) and test in g.values for g in guards):
                    for loop in ast.walk(self.functions[scope]):
                        if not isinstance(loop, ast.For) or branch not in ast.walk(loop):
                            continue
                        for call in ast.walk(loop.iter):
                            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                                    and call.func.attr == "split" and isinstance(call.func.value, ast.Name)):
                                continue
                            for raw in self.values.get((scope, call.func.value.id), ()):
                                if (isinstance(raw, ast.Call) and isinstance(raw.func, ast.Attribute)
                                        and raw.func.attr == "get" and raw.args and isinstance(raw.args[0], ast.Constant)
                                        and isinstance(raw.args[0].value, str) and re.fullmatch("[A-Z_][A-Z_0-9]*", raw.args[0].value)):
                                    return members | {"{setting:" + raw.args[0].value + "}"}
                    return members | {"{" + name + "}"}
        return set()

    def permitted(self, scope, key, line, allowed):
        for stmt in self.functions[scope].body:
            if not isinstance(stmt, ast.If) or not isinstance(stmt.test, ast.Compare):
                continue
            cond = stmt.test
            if len(cond.ops) != 1 or ast.unparse(cond.left) != key:
                continue
            inside = stmt.body[0].lineno <= line <= stmt.body[-1].end_lineno
            excluded = line > stmt.end_lineno and isinstance(stmt.body[-1], (ast.Return, ast.Raise))
            if (inside and isinstance(cond.ops[0], ast.In)) or (excluded and isinstance(cond.ops[0], ast.NotIn)):
                members = self.literal_members(scope, cond.comparators[0])
                if members is not None:
                    allowed = members if allowed is None else allowed & members
        return allowed

    def accepted(self, scope, key, options, line):
        # Ignore destinations excluded by an earlier return on the basename.
        for stmt in self.functions[scope].body:
            if stmt.lineno >= line:
                break
            if not isinstance(stmt, ast.If) or not stmt.body or not isinstance(stmt.body[-1], ast.Return):
                continue
            cond = stmt.test
            if (isinstance(cond, ast.Compare) and ast.unparse(cond.left) == key + ".name"
                    and len(cond.ops) == 1 and isinstance(cond.ops[0], (ast.Eq, ast.NotEq))):
                names = self.paths_for(scope, cond.comparators[0])
                if not any("{" in n for n in names):
                    options = {p for p in options if "{" in p.split("/")[-1] or
                               (p.split("/")[-1] in names) == isinstance(cond.ops[0], ast.NotEq)}
        return options

    def file_keys(self, scope, argument):
        """Follow keys only. A journal's payloads are never path candidates."""
        mapping = argument
        if isinstance(argument, ast.Name):
            prior = [v for v in self.values.get((scope, argument.id), ()) if v.lineno < argument.lineno]
            if prior:
                mapping = prior[-1]
        if not isinstance(mapping, ast.Dict):
            return {"{runtime-key}"}
        keys = list(mapping.keys)
        if isinstance(argument, ast.Name) and scope in self.functions:
            for node in ast.walk(self.functions[scope]):
                if not mapping.lineno < getattr(node, "lineno", 0) < argument.lineno:
                    continue
                if (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store)
                        and ast.unparse(node.value) == argument.id):
                    keys.append(node.slice)
                if isinstance(node, ast.Call) and ast.unparse(node.func) == argument.id + ".update":
                    for extra in node.args:
                        keys.extend(extra.keys if isinstance(extra, ast.Dict) else [None])
                    keys.extend(ast.Constant(value=kw.arg) if kw.arg else None for kw in node.keywords)
        return {p for k in keys for p in (self.paths_for(scope, k) if k else {"{runtime-key}"})}

    def captures(self, scope, path):
        outer = self.functions.get(scope.rpartition(".")[0])
        return outer and any("{" + arg.arg + "}" in path for arg in outer.args.args)

    def trace(self, scope, path, line, chain=(), limits=None):
        """Follow a forwarded file argument only along its own call sites."""
        if (scope == "__main__.main" and "{options.apply_from}" in path and chain
                and self.symbol(scope, chain[-1][1].func) == "update.apply_candidate"):
            for base, handoff, inherited in self.handoffs:
                # On resume, the state comes from CHRONICLE_UPDATE_STATE. Only the
                # upgrade itself receives the recorded previous release directory.
                if inherited and not any(
                        caller == "update.apply_candidate" and self.symbol(caller, site.func) == "upgrade.upgrade"
                        for caller, site in chain):
                    continue
                yield path.replace("{options.apply_from}", base), (*chain, *handoff)
        for caller, site, token, bases in self.cli_routes.get(scope, ()):
            if token in path:
                for base in sorted(bases):
                    yield path.replace(token, base), (*chain, (caller, site))
        if scope == "selfcheck.main" and "{args[2]}" in path:
            for caller, site, slots in self.backup_calls:
                for target in self.expand({path}, slots, lambda values: values):
                    # expand consumed the filename. The marker also ascends the stage's last directory.
                    yield re.sub(r"/(?!\.\.?/)[\w.-]+/\.\./", "/", target, count=1), (*chain, (caller, site))
        params = self.functions.get(scope)
        # Atomic writers already record each caller's destination. Their private
        # random scratch file has one lifetime and never crosses a caller boundary.
        if params and "{temporary}" in path and scope.rsplit(".", 1)[-1] in ("write_text", "write_bytes"):
            yield path, chain
            return
        if params and len(chain) < 6:
            positional = params.args.posonlyargs + params.args.args
            defaults = {a.arg: v for a, v in zip(reversed(positional), reversed(params.args.defaults))}
            defaults.update({a.arg: v for a, v in zip(params.args.kwonlyargs, params.args.kw_defaults) if v})
            names = {a.arg for a in (*positional, *params.args.kwonlyargs)}
            # Forward only the selected command slot, never every switch in a CLI vector.
            slot = re.search(r"\{(\w+)\[(\d+)\]@([\w-]+)\}", path)
            if slot and slot[1] in names and scope in self.callers:
                found = False
                for caller, call in self.callers[scope]:
                    if (caller, call) in chain:
                        continue
                    vector = self.bindings(scope, call).get(slot[1])
                    if isinstance(vector, ast.Name):
                        token = "{" + vector.id + slot[0][len(slot[1]) + 1:]
                    elif isinstance(vector, (ast.List, ast.Tuple)) and int(slot[2]) < len(vector.elts):
                        action, arg = vector.elts[0], vector.elts[int(slot[2])]
                        if isinstance(action, ast.Constant) and action.value != slot[3]:
                            continue
                        if not isinstance(arg, ast.Attribute):
                            continue
                        token = "{" + ast.unparse(arg) + "@" + slot[3] + "}"
                    else:
                        continue
                    found = True
                    yield from self.trace(caller, path.replace(slot[0], token), call.lineno, (*chain, (caller, call)))
                if found:
                    return
            choice = re.search(r"\{or:(\w+)\|(\w+)\}", path)
            key_inputs = names.intersection(re.findall(r"\{keys:(\w+)\}", path))
            for key in key_inputs:
                path = path.replace("{keys:" + key + "}", "{" + key + "}")
            used = names.intersection(re.findall(r"\{(\w+)(?:\.name)?\}", path))
            if choice:
                used.update(choice.groups())
            outer = scope.rpartition(".")[0]
            if not used and self.captures(scope, path):
                # Local callbacks capture the same parameters whether invoked directly or passed on.
                for caller, call in self.calls:
                    if caller == outer and (self.symbol(outer, call.func) == scope or
                                            any(isinstance(a, ast.Name) and outer + "." + a.id == scope for a in call.args)):
                        yield from self.trace(outer, path, call.lineno, (*chain, (caller, call)))
                        return
            if used:
                found = False
                for caller, call in self.callers.get(scope, ()):
                    if (caller, call) in chain:
                        continue
                    args = self.bindings(scope, call)
                    if not used.intersection(args.keys() | defaults.keys()):
                        continue
                    # A write_text/write_bytes call already owns its atomic replacement.
                    if caller.rsplit(".", 1)[-1] in ("write_text", "write_bytes"):
                        found = True
                        continue
                    selected = path
                    if choice:
                        first, fallback = choice.groups()
                        bound = args.get(first, defaults.get(first))
                        if isinstance(bound, ast.Name):
                            prior = [v for v in self.values.get((caller, bound.id), ()) if v.lineno < call.lineno]
                            if prior:
                                bound = prior[-1]
                        if isinstance(bound, ast.Call) and ast.unparse(bound.func).split(".")[-1] in ("Path", "with_name", "with_suffix"):
                            selected = path.replace(choice[0], "{" + first + "}")
                        elif isinstance(bound, ast.Constant) and not bound.value:
                            selected = path.replace(choice[0], "{" + fallback + "}")
                        else:
                            for key in (first, fallback):
                                if key in args:
                                    for p in self.paths_for(caller, args[key]):
                                        yield from self.trace(caller, path.replace(choice[0], p), call.lineno, (*chain, (caller, call)))
                            found = True
                            continue
                    inputs = {n: args.get(n, defaults.get(n)) for n in used if (n in args or n in defaults)
                              and (not choice or "{" + n + "}" in selected)}
                    if any(isinstance(v, ast.Constant) and v.value is None for v in inputs.values()):
                        continue
                    values = {n: self.file_keys(caller, v) if n in key_inputs else self.paths_for(caller if n in args else scope, v)
                              for n, v in inputs.items()}
                    forwarded = {}
                    for key, options in values.items():
                        # A script's "." depends on its working directory. Keep the symbolic
                        # root alongside the checkout files expanded by source_members.
                        if caller in self.shell_args and options == {"."}:
                            options = {"{" + key + "}"}
                        if options == {"{dynamic}"} and isinstance(args.get(key), ast.Name):
                            options = {"{" + ast.unparse(args[key]) + "}"}
                        allowed = self.permitted(scope, key, line, (limits or {}).get(key))
                        arg = args.get(key)
                        if isinstance(arg, ast.Name) and caller in self.functions and options == {"{" + arg.id + "}"}:
                            allowed = self.permitted(caller, arg.id, call.lineno, allowed)
                        if allowed is not None:
                            if (isinstance(arg, ast.Name) and caller in self.callers
                                    and options == {"{" + arg.id + "}"}):
                                forwarded[arg.id] = allowed
                            else:
                                options = allowed if any("{" in p for p in options) else allowed & options
                        values[key] = self.accepted(scope, key, options, line)
                    if not all(values.values()):
                        found = True
                        continue
                    for target in sorted(self.expand({selected}, values, lambda value: value)):
                        # A named CLI argument or a directory returned by a known function
                        # is more precise than a forwarded parameter, even with a dynamic leaf.
                        if ("{temporary}" not in path and
                                not target.startswith(("{options.", "{result:")) and
                                not any("{" + n + "}" in path.split("/")[-1] or "{" + n + ".name}" in path for n in used)
                                and not (target == path and caller != scope and (caller in self.callers or self.captures(caller, target)))
                                and (target == path or "{" in target.partition("/")[2] or target.startswith(("{dynamic}", "$")))):
                            continue
                        found = True
                        yield from self.trace(caller, target, call.lineno, (*chain, (caller, call)), forwarded)
                if found:
                    return
                available = {n: v for n, v in defaults.items() if n in used and not (isinstance(v, ast.Constant) and v.value is None)}
                if available:
                    for target in sorted(self.expand({path}, available, lambda val: self.paths_for(scope, val))):
                        yield target, chain
                    if used <= available.keys():
                        return
        if (match := re.fullmatch(r"\{(\w+)\}", path)) and (args := list(self.verify_arguments(scope, match[1]))):
            for arg in args:
                yield "selfhost/" + arg, chain
            return
        yield path, chain

    def operations(self, scope, node):
        func = node.func
        method = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if ast.unparse(func) == "tempfile.mkstemp":
            yield method, node, False
        elif method in ("read_text", "read_bytes", "write_text", "write_bytes", "unlink"):
            if method == "unlink" and ast.unparse(func) == "os.unlink" and node.args:
                arg = node.args[0]
                yield method, arg.value if isinstance(arg, ast.Attribute) and arg.attr == "name" else arg, False
            elif isinstance(func, ast.Attribute) and self.symbol(scope, func) not in self.functions:
                yield method, func.value, method.startswith("read")
            elif node.args:
                yield method, node.args[0], method.startswith("read")
        elif method == "run" and node.args and isinstance(node.args[0], ast.List):
            argv = node.args[0].elts
            if (len(argv) >= 4 and isinstance(argv[0], ast.Constant) and argv[0].value == "rsync"
                    and isinstance(argv[-3], ast.Constant) and argv[-3].value == "--"):
                yield from self.transfer("rsync", *argv[-2:])
        elif method in ("rmtree", "rmdir") and ast.unparse(func) in ("shutil.rmtree", "os.rmdir") and node.args:
            yield method, node.args[0], False
        elif method in ("rmdir", "mkdir", "touch") and isinstance(func, ast.Attribute):
            yield method, func.value, False
        elif (method in ("copy2", "copy", "copyfile", "copytree", "move", "rename", "link", "replace")
              and ast.unparse(func) in ("shutil.copy2", "shutil.copy", "shutil.copyfile", "shutil.copytree",
                                    "shutil.move", "os.rename", "os.link", "os.replace") and len(node.args) >= 2):
            yield from self.transfer(method, *node.args[:2])
        elif method in ("rename", "replace") and isinstance(func, ast.Attribute) and len(node.args) == 1 and not node.keywords:
            source, dest = func.value, node.args[0]
            swap = self.swaps.get((scope, ast.unparse(source), ast.unparse(dest)))
            if swap and swap.lineno < node.lineno:
                test = swap.test
                inverse = test.operand if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not) else ast.UnaryOp(ast.Not(), test)
                yield from self.transfer(method, source, dest, " if " + ast.unparse(inverse))
                yield from self.transfer(method, dest, source, " if " + ast.unparse(test))
            else:
                yield from self.transfer(method, source, dest)
        elif method == "open":
            fn = ast.unparse(func)
            if fn == "os.open" and len(node.args) >= 2:
                # An open for flock or directory fsync alone does not read the file.
                flags = ast.unparse(node.args[1])
                if scope in self.shell_args:
                    if isinstance(node.args[1], ast.Name):
                        assignments = self.values.get((scope, node.args[1].id), ())
                        if len(assignments) == 1 and assignments[0].lineno < node.lineno:
                            flags = ast.unparse(assignments[0])
                    if "O_CREAT" not in flags:
                        return
                else:
                    body = self.functions.get(scope)
                    if not body or not any(isinstance(c, ast.Call) and ast.unparse(c.func) in
                                           ("os.read", "os.write", "os.fdopen") for c in ast.walk(body)):
                        return
                if "O_DIRECTORY" in flags or ast.unparse(node.args[0]).endswith(".parent"):
                    return
                for flag, read in (("O_RDONLY", True), ("O_WRONLY", False), ("O_RDWR", True), ("O_RDWR", False)):
                    if flag in flags:
                        target = node.args[0]
                        for kw in node.keywords:
                            row = self.columns.get(kw.value)
                            if kw.arg == "dir_fd" and row and row[1] == 3 and isinstance(row[0], ast.Call) and ast.unparse(row[0].func) == "os.fwalk":
                                folder = ast.Name(id="folder", ctx=ast.Load())
                                self.columns[folder] = (row[0], 0)
                                target = ast.BinOp(left=folder, op=ast.Div(), right=target)
                        yield "os.open " + flag, target, read
            elif fn in ("open", "gzip.open", "tarfile.open") and node.args:
                yield from self.open_modes(node, node.args[0], node.args[1:])
            elif isinstance(func, ast.Attribute) and node.args and isinstance(node.args[0], ast.Constant):
                yield from self.open_modes(node, func.value, node.args)

    @staticmethod
    def transfer(method, source, dest, guard=""):
        yield method + " source" + guard, source, True
        if method in ("rename", "replace", "move"):
            yield method + " remove" + guard, source, False
        yield method + " destination" + guard, dest, False

    @staticmethod
    def open_modes(node, target, args):
        mode = args[0] if args else next((k.value for k in node.keywords if k.arg == "mode"), ast.Constant("r"))
        if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            if "r" in mode.value or "+" in mode.value:
                yield "open " + mode.value, target, True
            if re.search("[wax+]", mode.value):
                yield "open " + mode.value, target, False

    def journal_field(self, scope, node, seen=()):
        """Follow a directory identity through tuple assignment and zip to its journal field."""
        if node in seen:
            return None
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            key = node.slice.value
            base = self.journal_field(scope, node.value, (*seen, node))
            if base and isinstance(key, str) and key.isidentifier():
                return base + "." + key
            if base and isinstance(key, int):
                return f"{base}[{key}]"
        if isinstance(node, ast.Name):
            if node in self.columns:
                rows, index = self.columns[node]
                if isinstance(rows, ast.Call) and ast.unparse(rows.func) == "zip" and index < len(rows.args):
                    source = rows.args[index]
                    limits = [a.slice.upper.value for a in rows.args if isinstance(a, ast.Subscript)
                              and isinstance(a.slice, ast.Slice) and a.slice.lower is None and a.slice.step is None
                              and isinstance(a.slice.upper, ast.Constant) and isinstance(a.slice.upper.value, int)
                              and a.slice.upper.value > 0]
                    if isinstance(source, ast.Subscript) and isinstance(source.slice, ast.Slice):
                        source = source.value
                    field = self.journal_field(scope, source, (*seen, node))
                    return field + (f"[:{min(limits)}]" if limits else "[*]") if field else None
            values = [v for v in self.values.get((scope, node.id), []) if v.lineno < node.lineno]
            if values and isinstance(values[-1], ast.Subscript):
                return self.journal_field(scope, values[-1], (*seen, node))
            return node.id
        return None

    def dispatches(self):
        """Match the isolated Python worker's indexed dispatch to its JSON argv producer."""
        tables = {}
        for module, node in self.calls:
            if module not in self.paths or not isinstance(node.func, ast.Subscript):
                continue
            for table in self.values.get((module, ast.unparse(node.func.value)), []):
                if isinstance(table, ast.Call) and ast.unparse(table.func) == "dict":
                    tables[self.paths[module].name] = {k.arg: self.symbol(module, k.value) for k in table.keywords}
        for wrapper, node in self.calls:
            if wrapper not in self.callers or not node.args or not isinstance(node.args[0], ast.List):
                continue
            payload = next((kw.value for kw in node.keywords if kw.arg == "input"), None)
            if not (isinstance(payload, ast.Call) and ast.unparse(payload.func) == "json.dumps" and payload.args
                    and isinstance(payload.args[0], ast.List) and payload.args[0].elts):
                continue
            action = ast.unparse(payload.args[0].elts[0])
            for part in ast.walk(node.args[0]):
                if not isinstance(part, ast.Constant) or not isinstance(part.value, str) or part.value not in tables:
                    continue
                for caller, call in self.callers[wrapper]:
                    selector = self.bindings(wrapper, call).get(action)
                    if not isinstance(selector, ast.Constant) or not isinstance(selector.value, str):
                        continue
                    target = tables[part.value].get(selector.value)
                    if target not in self.functions:
                        continue
                    args = self.functions[target].args.args
                    fields, flags = {}, {}
                    for key, val in zip(args, call.args[1:]):
                        if isinstance(val, ast.Constant) and isinstance(val.value, bool):
                            flags[key.arg] = val.value
                        elif (field := self.journal_field(caller, val)) and "." in field:
                            fields[key.arg] = field
                    yield caller, call, target, fields, flags

    def worker_paths(self, dispatches, scope, raw, action):
        for caller, call, fields, flags in dispatches.get(scope, ()):
            guard = action.partition(" if ")[2]
            key = guard.removeprefix("not ")
            if key in flags and flags[key] == guard.startswith("not "):
                continue
            for param, field in fields.items():
                token = "{" + param + "}[0]"
                if token in raw:
                    yield raw.replace(token, "{" + field + "[0]}"), ((caller, call),)

    def source_members(self, scope, path):
        """Only expand checkout globs. A deployed directory can still differ."""
        match = re.fullmatch(r"\{(\w+)\}(?:/([\w./*-]+\.(?:py|sh|sql|yml)))?", path)
        if not match:
            return
        name, pattern = match.groups()
        if pattern:
            for base in sorted(set(self.checkout_roots(scope, name))):
                yield from self.members_under(base, pattern)
        else:
            for arg in self.verify_arguments(scope, name):
                yield from self.members_under(PurePosixPath("selfhost"), arg)

    def verify_arguments(self, scope, name):
        if body := self.verify_script(scope, name):
            # The shell expands these arguments before the inline Python receives them.
            fn = self.functions[scope]
            for run in re.finditer(r"python3 - ([\w./* -]+) <<'PY'\n(.*?)\nPY\n", body, re.DOTALL):
                if (f"from chronicle_ops.{self.modules[scope]} import {fn.name}\n" in run[2]
                        and f"{fn.name}(sys.argv[1:])" in run[2]):
                    for arg in run[1].split():
                        if arg.endswith((".yml", ".yaml")):
                            yield arg

    def members_under(self, base, pattern):
        prefix, star, tail = pattern.partition("*")
        folder, _, leaf = prefix.rpartition("/")
        if "/" in tail.removeprefix("*/") or pattern.startswith("/") or ".." in pattern.split("/"):
            return
        source = base / folder
        # Never enumerate arbitrary deployment folders, even under selfhost.
        if source == PurePosixPath("selfhost"):
            if "/" in tail:
                return
        elif source.parts[:2] not in (("selfhost", "monitoring"), ("selfhost", "overlays"),
                                     ("selfhost", "chronicle_ops"), ("chronicle-server", "src")):
            return
        directory = self.root / source
        if directory.resolve() != directory:
            return
        for member in sorted(directory.glob(leaf + star + tail)):
            if not member.is_symlink() and member.is_file():
                yield member.relative_to(self.root).as_posix()

    def verify_script(self, scope, name):
        fn = self.functions.get(scope)
        script = self.root / "selfhost/verify-config.sh"
        if fn and fn.args.args and fn.args.args[0].arg == name and script.resolve() == script and script.is_file():
            shell = "\n".join(s for s in script.read_text().splitlines() if not s.lstrip().startswith("#"))
            body = shell.partition('cd "$(dirname "$0")" || exit 1')[2]
            return re.split(r"\n[ \t]*cd\s", body, maxsplit=1)[0]
        return ""

    def checkout_roots(self, scope, name, seen=(), omitted=None):
        """Follow forwarded parameters back to script-relative checkout paths."""
        fn = self.functions.get(scope)
        if not fn or scope in seen or name not in {a.arg for a in fn.args.args}:
            return
        module = self.modules[scope]
        if body := self.verify_script(scope, name):
            imported = f"from chronicle_ops.{module} import {fn.name}"
            if re.search(rf"{re.escape(imported)}[;\n][^\n]*\b{fn.name}\(['\"]\.['\"]\s*[,)]", body):
                yield PurePosixPath("selfhost")
        for caller, call in self.callers.get(scope, ()):
            args = self.bindings(scope, call)
            if omitted in args or name not in args or any(kw.arg is None for kw in call.keywords):
                continue
            expr = args[name]
            if (isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.Or)
                    and len(expr.values) == 2 and caller in self.functions):
                override, fallback = expr.values
                params = self.functions[caller].args
                defaults = {a.arg: v for a, v in zip(reversed(params.args), reversed(params.defaults))}
                default = defaults.get(ast.unparse(override))
                if isinstance(default, ast.Constant) and default.value is None and isinstance(fallback, ast.Name):
                    yield from self.checkout_roots(caller, fallback.id, (*seen, scope), ast.unparse(override))
                continue
            if isinstance(expr, ast.Name):
                yield from self.checkout_roots(caller, expr.id, (*seen, scope))
            module = self.modules[caller]
            if self.paths[module].parent != self.root / "scripts":
                continue
            options = [expr]
            if isinstance(expr, ast.Attribute):
                for parsed in self.values.get((caller, ast.unparse(expr.value)), ()):
                    if isinstance(parsed, ast.Call) and isinstance(parsed.func, ast.Attribute) and parsed.func.attr == "parse_args":
                        method = ast.unparse(parsed.func.value) + ".add_argument"
                        options.extend(kw.value for owner, node in self.calls
                                       if owner == caller and ast.unparse(node.func) == method and node.args
                                       and isinstance(node.args[0], ast.Constant) and node.args[0].value == "--" + expr.attr
                                       for kw in node.keywords if kw.arg == "default")
            for value in options:
                base = PurePosixPath()
                if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div) and isinstance(value.right, ast.Constant):
                    if not isinstance(value.right.value, str) or value.right.value != "selfhost":
                        continue
                    base = PurePosixPath(value.right.value)
                    value = value.left
                if isinstance(value, ast.Name) and (caller, value.id) not in self.values:
                    if caller in self.functions and value.id in {a.arg for a in self.functions[caller].args.args}:
                        continue
                    roots = self.values.get((module, value.id), ())
                    if len(roots) == 1 and ast.unparse(roots[0]) == "Path(__file__).resolve().parents[1]":
                        yield base

    @staticmethod
    def file_family(path, origin):
        """Share a selector across sites only when its storage identity is grounded."""
        if "{dynamic}" in path or "{runtime-key}" in path:
            return path, None
        origin = origin.partition("@")[0]
        if path.startswith("{cwd:") or path == "../.." or path.endswith("/.."):
            return path, "directory relative to the process working directory"
        if re.search(r"\{(?:argv[}\[]|args\[|options\.)", path):
            # Two scripts' positional arguments are independent inputs.
            return re.sub(r"\{(argv[}\[]|args\[|options\.)", r"{" + origin + r":\1", path), "command argument to " + origin
        if "{shell:" in path:
            return path, "shell argument supplied by " + origin
        if "{setting:" in path or "{environment:" in path:
            return path, "operator configuration selects the location"
        if "{result:" in path:
            return path, "installation layout determines the directory"
        if re.search(r"\{\w+\.\w+[^}]*\[0\]\}", path):
            return path, "directory identity from the move journal"
        if "*" in path:
            return path, "files matching the pattern at execution"
        if re.search(r"\{(?:uuid|pid|temporary|time_ns|strftime)\}", path):
            return path, "generated filename"
        if re.fullmatch(r"\{\w+\.\w+\}", path):
            return path, "path from the recorded field"
        if re.search(r"[/\w.-]+", re.sub(r"\{[^}]*\}(?:\[\d+\])*", "", path).strip("/.")):
            return path, "path pattern with runtime components"
        return path, None

    def edges(self):
        emitted = set()

        def unique(edge):
            sig = tuple(edge[k] for k in ("file", "line", "column", "from", "to", "when"))
            if sig not in emitted:
                emitted.add(sig)
                yield edge

        dispatches: dict[str, list] = {}
        for caller, call, target, fields, flags in self.dispatches():
            dispatches.setdefault(target, []).append((caller, call, fields, flags))
        bound_calls = set()
        for scope, node in self.calls:
            module = self.modules[scope]
            # Release tools supply arguments to operators. Don't inventory their own build outputs.
            if ((module in self.shell_args and self.paths[module].parent != self.root / "selfhost")
                    or self.paths[module].parent in self.caller_dirs):
                continue
            for action, target, read in self.operations(scope, node):
                owner = scope[len(module) + 1:] or self.shell_owners.get(module, "")
                self.active = self.guards.get(node, {})
                for raw in sorted(self.paths_for(scope, target)):
                    if read and raw.startswith("{"):
                        for member in self.source_members(scope, raw):
                            edge = _edge(self.root, self.paths[module], node.lineno, owner, "file", member, action, True)
                            yield from unique({**edge, "column": node.col_offset + 1, "to": scope,
                                               "effect": "Current checkout member of " + raw})
                    workers = list(self.worker_paths(dispatches, scope, raw, action))
                    for path, chain in workers or self.trace(scope, raw, node.lineno):
                        if not workers and not self.allowed_path(scope, node, target, path, chain):
                            continue
                        if workers:
                            bound_calls.add(chain[0][1])
                        path = re.sub(r"^\{(?!dynamic\})(\w+)\}(?=/)", r"$\1", str(PurePosixPath(path)))
                        dynamic = "{" in path or "*" in path or path.endswith("/..")
                        origin = chain[-1][0] if chain else scope
                        if dynamic:
                            path, reason = self.file_family(path, origin)
                        edge = _edge(self.root, self.paths[module], node.lineno, owner or "<module>",
                                     "file", path, action, read)
                        edge["column"] = node.col_offset + 1
                        if dynamic:
                            if reason:
                                edge["runtime"] = reason
                            else:
                                edge["kind"] = "unresolved"
                                edge["from" if read else "to"] = f"Unresolved file:{path} in {scope}"
                            edge["effect"] = f"{action} on file:{path} ({reason or 'unresolved file argument'})"
                        elif "$" in path:
                            edge["effect"] += " (symbolic root)"
                        op = "to" if read else "from"
                        if chain:
                            guard = action.partition(" if ")[2] if workers else ""
                            edge[op] += " [file:" + path + (" if " + guard if guard else "") + "]"
                        yield from unique(edge)
                        for caller, call in chain:
                            via = edge[op]
                            other = caller if call is chain[-1][1] else f"{caller} [file:{path}]"
                            edge = {"section": "Self-host", "kind": "call", "line": call.lineno,
                                    "column": call.col_offset + 1,
                                    "file": str(self.paths[self.modules[caller]].relative_to(self.root)),
                                    "when": action, "effect": f"Via {via} for file:{path}",
                                    "from": via if read else other, "to": other if read else via}
                            yield from unique(edge)

        for target, sites in dispatches.items():
            for caller, call, _, flags in sites:
                if call not in bound_calls:
                    when = " ".join([target.split(".")[-1], *(f"{k}={v}" for k, v in flags.items())])
                    yield from unique({"section": "Self-host", "kind": "call", "line": call.lineno,
                                       "column": call.col_offset + 1, "from": caller, "to": target,
                                       "file": str(self.paths[self.modules[caller]].relative_to(self.root)),
                                       "when": when, "effect": f"Dispatch to {target}"})


def _operator(root):
    yield from _Files(root).edges()


def scan(root):
    return [*_browser(root), *_operator(root)]
