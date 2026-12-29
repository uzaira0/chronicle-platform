"""Current Android and iOS storage dependencies, at direct reader/writer sites."""

from __future__ import annotations

import re
import sqlite3
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from storage_dependencies import (
    _DDL,
    _SQL_COMMENT,
    _blank,
    _references,
    ast_nodes,
    ast_nodes_text,
)

_SQL = re.compile(
    r'\b(?:SELECT|WITH(?:\s+RECURSIVE)?\s+\w+\s+AS|CREATE\s+(?:TEMP(?:ORARY)?\s+)?(?:TABLE|VIEW)'
    r'|UPDATE\s+\S+\s+(?:AS\s+\S+\s+)?SET|DELETE\s+FROM|INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO)\s', re.IGNORECASE)
_TRIGGER = re.compile(r'\bCREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w$]+)', re.IGNORECASE)
_TYPE = re.compile(r'\b(?:class|enum(?:\s+class)?|struct|actor|extension|interface|object)\s+([\w.]+)')
_FUNCTION = re.compile(r'\b(?:func|fun)\s+(?:<[^>]+>\s*)?([\w.]+)\s*(?:<[^>]+>\s*)?\(')
_DEFAULTS = re.compile(
    r'^(?:self\.)?(?:defaults|settings|UserDefaults\.standard)\s*\.\s*'
    r'(set|removeObject|data|string|bool|object|integer|double|float|array|stringArray|dictionary|url)\s*\(')
_PROPERTY = re.compile(r'\b(?:var|let|val)\s+(\w+)')
_LITERAL = re.compile(r'"([^"\\\n]+)"$')


def _sites(path, nodes):
    """Walk nested declarations once. Local variables belong to their enclosing function."""
    stack: list[tuple[int, str, str]] = []
    for node in nodes:
        span = node["range"]["byteOffset"]
        while stack and stack[-1][0] <= span["start"]:
            stack.pop()
        owner, method = stack[-1][1:] if stack else ("", "")
        kind, text = node["ruleId"], node["text"]
        if kind in ("class_declaration", "object_declaration") and (match := _TYPE.search(text)):
            owner, method = (owner + "." if owner else "") + match[1], ""
        elif kind == "function_declaration" and (match := _FUNCTION.search(text)):
            method = match[1]
        elif kind == "init_declaration":
            method = "init"
        elif kind == "property_declaration" and not method and (match := _PROPERTY.search(text)):
            method = match[1]
        if kind.endswith("_declaration"):
            stack.append((span["end"], owner, method))
        yield kind, text, node["range"]["start"]["line"] + 1, owner or path.stem, method


def _edge(platform, file, line, operation, store, action, read, resolved=True):
    target = f"{platform}.{store}" if resolved else f"Unresolved: {platform}.{store}"
    start, end = (target, operation) if read else (operation, target)
    effect = ("Reads " if read else "Writes ") + target if resolved else target
    return {"section": platform, "from": start, "to": end, "file": file, "line": line,
            "when": action, "effect": effect,
            "kind": ("read" if read else "write") if resolved else "unresolved"}


_PARAM = re.compile(r'\$\{([\w.]+)\}|\$(\w+)|\\\(([\w.]+)\)')


def _table_sets(nodes, entries, loops):
    """Evaluate bounded Kotlin collections, then follow the arguments to SQL adapters.

    The sets denote possible targets across builds and runs. Runtime predicates can
    narrow a set, but an unknown source of table names must stay unresolved.
    """
    enum_names = {symbol.split(".")[0] for symbol in entries}
    if not enum_names:
        return

    def scalar(expr):
        if literal := _NAME.fullmatch(expr.strip()):
            return literal[1]
        return entries.get(expr.strip().removesuffix(".tableName"), (None,))[0]

    def collection(expr, scope):
        result: set[str] = set()
        subtract = False
        for part in re.split(r'\s+([+-])\s+', expr.strip()):
            if part in ("+", "-"):
                subtract = part == "-"
                continue
            if match := re.fullmatch(r'(\w+)\.entries\.filter\s*\{([^{}]+)\}'
                                     r'(?:\.map(?:To\(hashSetOf\(\)\))?\s*\{\s*it.tableName\s*\})?', part):
                values = {k: v for k, v in entries.items() if k.startswith(match[1] + ".")}
                for condition in match[2].split("&&"):
                    condition = condition.strip()
                    if condition == "it.uploaded":
                        values = {k: v for k, v in values.items() if v[1]}
                    elif exclude := re.fullmatch(r'it\s*!=\s*(\w+\.\w+)', condition):
                        values.pop(exclude[1], None)
                    elif not re.fullmatch(r'it\.name in \w+', condition):
                        return set()
                names = {table for table, _ in values.values()}
            elif items := re.fullmatch(r'(?:list|set)Of\(([^()]*)\)', part):
                names = {scalar(item) for item in items[1].split(",") if item.strip()}
            elif part in scope:
                names = scope[part]
            else:
                names = {scalar(part)}
            if not names or None in names:
                return set()
            if subtract:
                result -= names
            else:
                result |= names
            subtract = False
        return result

    scopes: defaultdict[Path, dict[str, set[str]]] = defaultdict(dict)
    sites, functions, lookup = {}, defaultdict(list), {}
    streams: set[str] = set()
    stream_fields: set[tuple[Path, str]] = set()
    for path, rows in nodes.items():
        # Only code that can supply queue tables or forward a reference to them.
        if not any("UploadQueueTable" in n["text"] or "QueueStream" in n["text"]
                   or "$" in n["text"] and n["ruleId"] == "string_literal" for n in rows):
            continue
        unit = [r for r in _sites(path, rows) if r[0] in ("property_declaration", "function_declaration",
                "call_expression", "for_statement", "when_expression", "if_expression", "string_literal")]
        sites[path] = unit
        stream_source = any("QueueStream<" in n["text"].replace(" ", "")
                            for n in rows if n["ruleId"].endswith("_declaration"))
        if stream_source:
            stream_fields.update((path, owner) for kind, text, _, owner, _ in _sites(path, rows)
                                 if kind == "class_declaration" and re.search(r"\bstream:\s*QueueStream<", text))
        for kind, text, _, owner, method in unit:
            if kind == "property_declaration":
                if ".entries.filter" in text and (prop := re.fullmatch(
                        r'(?:\w+\s+)*val\s+(\w+)\s*=\s*(.*)', text, re.DOTALL)):
                    names = collection(prop[2], scopes[path])
                    if names:
                        scopes[path][prop[1]] = names
                        scopes[path][owner + "." + prop[1]] = names
                registration = stream_source and re.match(r'override\s+val table\s*=\s*(\w+\.\w+)$', text)
            elif kind == "call_expression" and text.startswith("DedicatedUploadSource("):
                registration = re.search(r'\btable\s*=\s*(\w+\.\w+)\s*[,)]', text)
            elif kind == "function_declaration":
                if fn := _FUNCTION.search(text):
                    functions[method].append((path, owner, text[fn.end():].split(")", 1)[0]))
                if re.search(r'\):\s*String\??\s*=\s*when\s*\(\w+\)', text):
                    lookup[path, method] = re.findall(r'^\s*(\w+\.\w+|else)\s*->\s*(.+)$', text, re.MULTILINE)
                continue
            else:
                continue
            if registration and registration[1] in entries:
                streams.add(scalar(registration[1]))

    def mapping(path, fn, excluded, seen=frozenset()):
        result = set()
        if fn in seen or not lookup.get((path, fn)):
            return {None}
        for branch, expr in lookup[path, fn]:
            if branch in excluded or expr == "null" or expr.startswith("error("):
                continue
            if helper := re.fullmatch(r'(\w+)\(\w+\)', expr):
                result.update(mapping(path, helper[1], excluded, seen | {fn}))
            else:
                result.add(scalar(expr))
        return result

    # Infer possible arguments for unique declarations only. Keep loop ranges,
    # table aliases and branch restrictions local to their method and source.
    stream_values = {}
    variables, calls, iterations, guards = {}, [], defaultdict(list), defaultdict(list)
    params = {}
    for method, definitions in functions.items():
        if len(definitions) != 1:
            continue
        path, owner, signature = definitions[0]
        for index, arg in enumerate(signature.split(",")):
            parameter = re.fullmatch(r'\s*(\w+)\s*:\s*(\w+|List<String>)(?:\s*=\s*(\w+))?\s*', arg)
            if parameter and (parameter[2] in enum_names or parameter[2] in ("List<String>", "String")):
                params[method, index] = (path, owner, parameter[1], parameter[3])
    for path, unit in sites.items():
        for kind, text, line, owner, method in unit:
            scope = path, owner, method
            end = line + text.count("\n")
            if kind == "property_declaration":
                if alias := re.fullmatch(r'val (\w+)\s*=\s*(\w+\.tableName|\w+\(\w+\))', text):
                    variables[scope, alias[1]] = alias[2]
                if (path, owner) in stream_fields and re.search(r'\bval (\w+)\s*=\s*stream\.table$', text):
                    stream_values[path, owner, method] = streams
            elif kind == "for_statement" and (loop := re.match(r'for \((\w+) in (\w+)\)', text)):
                iterations[scope].append((line, end, loop[1], loop[2]))
            elif kind == "call_expression":
                if loop := re.search(r'(?:^|\n)\s*(\([^()\n]+\)|\w+(?:\.entries\.filter\s*\{[^{}]+\})?)'
                                     r'\s*\.forEach\s*\{\s*(?:(\w+)\s*->)?', text):
                    iterations[scope].append((line, end, loop[2] or "it", loop[1].strip("()")))
                if call := re.fullmatch(r'(?:(\w+)\.)?(\w+)\((.*)\)', text, re.DOTALL):
                    for index, arg in enumerate(call[3].split(",")):
                        target = params.get((call[2], index))
                        if not target or (call[1] and call[1] != target[1]):
                            continue
                        if re.fullmatch(r'[\w.]+|"[\w.]+"', arg.strip()):
                            calls.append((scope, line, arg.strip(), (target[0], target[1], call[2]), target[2]))
            elif kind == "if_expression":
                if cond := re.match(r'if \((?:\w+ != null && )?(\w+)\s*([!=]=)\s*(\w+\.\w+)\)', text):
                    start = text.find("else") if cond[2] == "==" else 0
                    if start >= 0:
                        guards[scope].append((line + text.count("\n", 0, start), end, cond[1], {cond[3]}, False))
            elif kind == "when_expression" and (case := re.match(r'when \((\w+)\)', text)):
                seen: set[str] = set()
                for offset, row in enumerate(text.splitlines()):
                    branch = re.match(r'\s*(else|(?:\w+\.\w+|"[\w.]+"(?:,\s*"[\w.]+")*))\s*->', row)
                    if branch:
                        other = branch[1] == "else"
                        labels = set(seen) if other else set(branch[1].split(", "))
                        guards[scope].append((line + offset, end, case[1], labels, not other))
                        seen.update(labels)
    supplied = defaultdict(set)
    for (method, _), (path, owner, param, default) in params.items():
        if default in scopes[path]:
            supplied[(path, owner, method), param].update(scopes[path][default])

    def possible(scope, line, raw):
        path, owner, _ = scope
        expr = variables.get((scope, raw), raw)
        if mapper := re.fullmatch(r'(\w+)\((\w+)\)', expr):
            excluded = {v for lo, hi, var, labels, _ in guards[scope] if lo <= line <= hi and var == mapper[2] for v in labels}
            return mapping(path, mapper[1], excluded)
        name = expr.removesuffix(".tableName")
        values = supplied[scope, name] or stream_values.get((path, owner, name), set()) or collection(expr, scopes[path])
        for lo, hi, label, source in iterations[scope]:
            if lo <= line <= hi and label == name:
                values = supplied[scope, source] or collection(source, scopes[path])
        for lo, hi, var, labels, include in reversed(guards[scope]):
            if lo <= line <= hi and var == name:
                allowed = {scalar(label) for label in labels}
                values = values & allowed if include else values - allowed
                break
        return values

    changed = True
    while changed:
        changed = False
        for scope, line, arg, dest, param in calls:
            values = possible(scope, line, arg)
            if values - supplied[dest, param]:
                supplied[dest, param].update(values)
                changed = True
    for path, unit in sites.items():
        for kind, text, line, owner, method in unit:
            if kind != "string_literal" or not _SQL.search(text):
                continue
            for name in re.findall(r'\b(?:FROM|INTO|JOIN|UPDATE)\s+[\x60"]?\$\{?([\w.]+)', text, re.IGNORECASE):
                values = possible((path, owner, method), line, name)
                if values and None not in values:
                    loops[path][line, name] = values
                    loops[path][line, ""] = (name, values)


def _sql_bindings(nodes):
    """Resolve finite literal loops, filtered enum entries and private SQL helper arguments."""
    enums: defaultdict[str, list[str]] = defaultdict(list)
    incomplete = set()
    entries = {}
    loops: defaultdict[Path, dict] = defaultdict(dict)
    arguments = defaultdict(set)
    for path, rows in nodes.items():
        for kind, text, _, owner, method in _sites(path, rows):
            if kind == "class_declaration" and re.search(
                    r'enum class \w+\(val tableName: String,.*val uploaded: Boolean = true\)', text):
                enums[owner] = []
            if kind == "enum_entry" and owner in enums:
                # Only a literal first field and a named flag or known default qualify.
                entry = re.match(r'\w+\("(\w+)",\s*listOf\([^()]*\)(?:,\s*uploaded\s*=\s*(\w+))?\)', text)
                if not entry or entry[2] not in (None, "true", "false"):
                    incomplete.add(owner)
                else:
                    entries[owner + "." + text.split("(", 1)[0]] = (entry[1], entry[2] != "false")
                    if entry[2] != "false":
                        enums[owner].append(entry[1])
            if kind == "function_declaration" and re.match(r"private\s+fun\s+", text) and (fn := _FUNCTION.search(text)):
                for i, arg in enumerate(text[fn.end():].split(")", 1)[0].split(",")):
                    if key := re.fullmatch(r'\s*(\w+)\s*:\s*String\s*', arg):
                        arguments[path, owner, method].add((i, key[1]))
    for path, rows in nodes.items():
        for kind, text, line, owner, method in _sites(path, rows):
            if kind == "for_statement" and (match := re.match(
                    r'for\s*\(\((\w+),[^)]+\)\s+in\s+listOf\((.*?)\)\)\s*\{', text, re.DOTALL)):
                names = re.findall(r'\bTriple\("(\w+)",', match[2])
                if names and len(names) == match[2].count("Triple("):
                    for i in range(line, line + text.count("\n") + 1):
                        loops[path][i, match[1]] = names
            elif kind == "call_expression":
                match = re.match(r'(\w+)\.entries\.filter\s*\{\s*it\.uploaded\s*\}\.forEach\s*\{\s*(\w+)\s*->'
                                 r'\s*val\s+(\w+)\s*=\s*\2\.tableName\b', text)
                if match and enums.get(match[1]) and match[1] not in incomplete:
                    for i in range(line, line + text.count("\n") + 1):
                        loops[path][i, match[3]] = enums[match[1]]
                if call := re.match(r'(\w+)\((.*)\)$', text, re.DOTALL):
                    for pos, param in arguments.get((path, owner, call[1]), ()):
                        args = call[2].split(",")
                        literal = _NAME.fullmatch(args[pos].strip()) if len(args) > pos else None
                        loops[path].setdefault((owner, call[1], param), set()).add(literal[1] if literal else None)
    _table_sets(nodes, {k: v for k, v in entries.items() if k.split(".")[0] not in incomplete}, loops)
    return loops


def _sql_strings(text, line, owner, method, bindings, sql_bindings):
    """Expand a single varying identifier only if its possible values are all known."""
    for token in _PARAM.finditer(text):
        name = next(g for g in token.groups() if g)
        known = sql_bindings.get((line, name)) or sql_bindings.get((owner, method, name))
        if not known and (bound := bindings.get((line, name))):
            items = [i.strip() for i in bound.strip("[]").split(",") if i.strip()]
            if all(_NAME.fullmatch(i) for i in items):
                known = [i.strip('"') for i in items]
        if known and None not in known:
            for value in sorted(known):
                def substitute(match: re.Match[str], v: str = value, k: str = name) -> str:
                    return v if k in match.groups() else match[0]

                yield _PARAM.sub(substitute, text)
            return
    yield text


def _sql(text):
    # Keep newline positions while normalizing SQLite's conflict clauses for the shared parser.
    sql = _SQL_COMMENT.sub(_blank, text.strip('"'))
    sql = re.sub(r'(?i)(?<=INSERT)(\s+OR\s+\w+)(?=\s+INTO)', _blank, sql)
    sql = re.sub(r'(?i)\bREPLACE(?=\s+INTO)', 'INSERT', sql)
    sql = re.sub(r'(?i)(?<=CREATE)\s+TEMP(?:ORARY)?(?=\s+(?:TABLE|VIEW))', _blank, sql)
    sql = _PARAM.sub(lambda m: "$dynamic_" + next(g for g in m.groups() if g).replace(".", "__"), sql)
    sql = re.sub(r'\$\{[^{}\n]*\}', '$dynamic_runtime', sql)
    return re.sub(r'"(\$dynamic_\w+)"', r'\1', sql.replace('\\"', '"').replace('`', '"'))


def _statements(sql):
    """Handle schema strings with multiple views and semicolons inside SQLite triggers."""
    start = 0
    for separator in re.finditer(";", sql):
        statement = sql[start:separator.end()]
        if sqlite3.complete_statement(statement):
            yield sql.count("\n", 0, start), statement
            start = separator.end()
    if sql[start:].strip():
        yield sql.count("\n", 0, start), sql[start:]


_NAME = re.compile(r'"([A-Za-z0-9_.:-]+)"$')
_PREF_ACTION = re.compile(
    r'\.(getSharedPreferences|deleteSharedPreferences|(?:get|put)(?:StringSet|String|Int|Boolean|Long|Float)|contains|all|remove|clear)$')
_KEYCHAIN_ACTION = re.compile(r'^(SecItem(?:CopyMatching|Update|Add|Delete))\s*\(\s*(\w+)')


def _keyed(platform, site: tuple[str, int, str], store, action, read, key, label, recipe="", runtime=None):
    """Link the known store independently of whether an individual item can be named."""
    access = _edge(platform, *site, store, action, read)
    if runtime:
        access["effect"] += f" ({label} chosen at runtime) {recipe}"
    elif not key:
        access["effect"] += f" (unresolved dynamic {label})"
        if recipe:
            access["effect"] += " " + recipe
    yield access
    if key:
        yield _edge(platform, *site, f"{store}.{key}", action, read)
    elif runtime and recipe:
        member = _edge(platform, *site, f"{store}.{recipe}", action, read)
        member["runtime"] = runtime
        yield member
    else:
        target = recipe or f"dynamic {label}"
        unresolved = _edge(platform, *site, f"{store}.{target}", action, read, False)
        unresolved["effect"] = ("Reads " if read else "Writes ") + unresolved["effect"] + f" ({label} chosen at runtime)"
        yield unresolved


def _app_bundle_ids(root: Path, module: str):
    """Follow app target -> configuration list -> literal product IDs.

    Tests and extensions have their own IDs. The Xcode project records build
    defaults only, so these are possible service names, never device evidence.
    """
    ios = root / "chronicle-ios"
    if ios.is_symlink():
        raise ValueError("Refusing a linked iOS source tree")
    for project in sorted(ios.glob("*.xcodeproj")):
        file = project / "project.pbxproj"
        if project.is_symlink() or file.is_symlink():
            raise ValueError(f"Refusing a linked Xcode project: {file.relative_to(root)}")
        if not file.is_file():
            continue
        text = file.read_text()
        objects = {m[2]: m for m in re.finditer(
            r'(?ms)^([ \t]+)(\w+)(?: /\*[^\n]*?\*/)? = \{\s*isa = (\w+);(.*?)^\1\};', text)}
        for target in objects.values():
            if (target[3] != "PBXNativeTarget" or 'productType = "com.apple.product-type.application";' not in target[4]
                    or not re.search(r'(?m)^\s*name = "?' + re.escape(module) + r'"?;', target[4])):
                continue
            ref = re.search(r'\bbuildConfigurationList = (\w+)', target[4])
            config = objects.get(ref[1]) if ref else None
            if not config or config[3] != "XCConfigurationList":
                continue
            group = re.search(r'\bbuildConfigurations = \(([^)]*)\);', config[4])
            if not group:
                continue
            for key in re.findall(r'(?m)^\s*(\w+)', group[1]):
                build = objects.get(key)
                if not build or build[3] != "XCBuildConfiguration":
                    continue
                bundle = re.search(r'(?m)^[ \t]*PRODUCT_BUNDLE_IDENTIFIER = "?([\w.-]+)"?;', build[4])
                if bundle:
                    line = text.count("\n", 0, build.start(4) + bundle.start()) + 1
                    yield bundle[1], f"{file.relative_to(root)}:{line}"


def _keychain(root, file, prefix, sites):
    # Join SecItem calls to the dictionary they actually use, through local copies
    # and query builders. Never inspect kSecValueData, or substitute runtime inputs.
    queries, aliases, calls = defaultdict(set), defaultdict(set), []
    services = set()
    possible: defaultdict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for kind, text, line, owner, method in sites:
        if kind == "property_declaration" and (var := _PROPERTY.search(text)):
            if re.search(r'\bstatic (?:let|var) \w+(?:: String)?\s*[={]\s*"', text):
                services.add(owner + "." + var[1])
                # Recognize the declared main-bundle interpolation and its nil fallback.
                bundle = re.search(r'[={]\s*"\\\(Bundle\.main\.bundleIdentifier\s*\?\?\s*"([\w.-]+)"\)([\w.-]+)"\s*\}?$', text)
                if bundle:
                    candidates = possible["Keychain." + owner + "." + var[1]]
                    candidates[bundle[1] + bundle[2]].add(f"{file}:{line} (fallback)")
                    for identifier, location in _app_bundle_ids(root, Path(file).parts[1]):
                        candidates[identifier + bundle[2]].add(location)
            if alias := re.fullmatch(r'\s*(?::\s*[^=]+)?=\s*(\w+)(?:\([^{}]*\))?', text[var.end():]):
                aliases[owner, method, var[1]].add(alias[1])
            if re.match(r'\s*(?::\s*[^=]+)?=\s*\[', text[var.end():]):
                symbol = var[1]
            else:
                continue
        elif kind == "function_declaration":
            symbol = method
            if not re.search(r'\{\s*(?:return\s+)?\[', text):
                continue
        elif kind == "call_expression" and (call := _KEYCHAIN_ACTION.match(text)):
            calls.append(((file, line, prefix + owner + "." + method), owner, method, call[1], call[2]))
            continue
        else:
            continue
        service = re.search(r'\bkSecAttrService\s+as String:\s*([^,\n]+)', text)
        if not service:
            continue
        value = service[1].strip()
        if re.fullmatch(r'\w+', value):
            scope = owner + "." + value
        elif value.startswith('"'):
            scope = owner + "." + method + "." + symbol
        else:
            continue
        account_literal = re.search(r'\bkSecAttrAccount\s+as String:\s*"([\w.-]+)"', text)
        runtime = re.search(r'\bkSecAttrAccount\s+as String:\s*([\w.]+)\s*[,}\]]', text)
        recipe = "{" + runtime[1] + "}" if runtime else ""
        identity = None
        if (runtime and kind == "function_declaration" and scope in services
                and re.search(r'\bfunc \w+\(\w+ ' + runtime[1] + r': String\)', text)
                and re.search(r'\bkSecClass as String:\s*kSecClassGenericPassword\b', text)):
            recipe = "{" + method + ".account}"
            identity = f"The account is the target identifier passed to {owner}.{method} at {file}:{line}."
        queries[owner, method, symbol].add(("Keychain." + scope, account_literal[1] if account_literal else None, recipe, identity))

    for site, owner, method, action, name in calls:
        read = action == "SecItemCopyMatching"
        seen = set()
        while name not in seen and len(aliases[owner, method, name]) == 1:
            seen.add(name)
            name = next(iter(aliases[owner, method, name]))
        choices = queries[owner, method, name] or queries[owner, name, name]
        if len(choices) == 1:
            store, account, recipe, identity = next(iter(choices))
            if identity and possible[store]:
                services_used = "; ".join(f"{key} from {', '.join(sorted(locations))}"
                                          for key, locations in sorted(possible[store].items()))
                identity += f" Possible service for this account: {services_used}."
            yield from _keyed("iOS", site, store, action, read, account, "account", recipe, identity)
            for service_name, locations in sorted(possible[store].items()):
                access = _edge("iOS", *site, "Keychain." + service_name, action, read)
                access["effect"] += f" (possible service for {store} from {', '.join(sorted(locations))})"
                yield access
        else:
            yield _edge("iOS", *site, "Keychain.query", action, read, False)


def _constant(constants, owner, expression, file_owner):
    seen = set()
    suffix = ""
    while (owner, expression) not in seen:
        seen.add((owner, expression))
        if literal := _NAME.fullmatch(expression):
            return literal[1] + suffix
        if joined := re.fullmatch(r'(\w+)\s*\+\s*"([\w.:-]+)"', expression):
            expression, suffix = joined[1], joined[2] + suffix
        if "." in expression:
            owner, expression = expression.rsplit(".", 1)
            file_owner = owner
        choices = constants.get((owner, expression)) or constants.get((file_owner, expression), ())
        if len(choices) != 1:
            break
        expression = next(iter(choices))
    return None


def _family(expr, owner, file_owner, constants, builders):
    """Name a dynamic key's recipe, without manufacturing an actual device key."""
    original = expr.strip()
    if call := re.match(r'^([\w.]+)\s*\(', original):
        name = call[1]
        if "." in name:
            namespace, name = name.rsplit(".", 1)
        else:
            namespace = owner
        recipes = builders.get((namespace, name)) or builders.get((file_owner, name), ())
        if len(recipes) != 1:
            return "{" + call[1] + "(…)}"
        expr = next(iter(recipes))
    if expr.startswith('"') and expr.endswith('"'):
        def template(match):
            symbol = next(x for x in match.groups() if x)
            value = _constant(constants, owner, symbol, file_owner)
            return value or "{" + symbol + "}"

        recipe = re.sub(r'\$\{([\w.]+?)(?:\.orEmpty\(\))?\}|\$(\w+)|\\\(([\w.]+)\)', template, expr[1:-1])
        if re.fullmatch(r'[\w.:{}-]+', recipe):
            return recipe
    if pair := re.fullmatch(r'("[\w.:-]+"|[\w.]+)\s*\+\s*([\w.]+)', expr):
        prefix = _constant(constants, owner, pair[1], file_owner)
        if prefix:
            return prefix + "{" + pair[2] + "}"
    return "{" + original + "}" if re.fullmatch(r'[\w.]+', original) else "{runtime}"


def _foreach(rows, swift):
    """Only expand bounded, explicit iteration. A nested loop may shadow the name."""
    bindings = {}
    pattern = (r'for\s+(\w+)\s+in\s+(\[[^][]*\](?:\s*\+\s*[\w.]+)*)\s*\{' if swift else
               r'(listOf\([^()]*\))\s*\.forEach\s*\{\s*(?:(\w+)\s*->)?')
    for node in rows:
        if node["ruleId"] != ("for_statement" if swift else "call_expression"):
            continue
        if found := re.match(pattern, node["text"]):
            name, expr = (found[1], found[2]) if swift else (found[2] or "it", found[1][7:-1])
            # Scope by enclosing AST span, not a global binding for a common variable like "it".
            for line in range(node["range"]["start"]["line"] + 1, node["range"]["end"]["line"] + 2):
                bindings[line, name] = expr
    return bindings


def _defaults_inputs(rows):
    """Read helper arguments in the enclosing file, including nested Swift functions."""
    params, calls = {}, defaultdict(list)
    for kind, text, _, owner, method in rows:
        if kind == "function_declaration" and (fun := _FUNCTION.search(text)):
            args = text[fun.end():].split(")", 1)[0].split(",")
            for i, arg in enumerate(args):
                if name := re.search(r'\b(\w+)\s*:\s*String\b', arg):
                    params[owner, method, name[1]] = i
        elif kind == "call_expression" and (call := re.fullmatch(r'(\w+)\((.*)\)', text, re.DOTALL)):
            calls[owner, call[1]].append(call[2].split(","))
    return {key: {args[i].strip() for args in calls[key[:2]] if len(args) > i} for key, i in params.items()}


def _swift_items(expr, owner, groups, seen=frozenset()):
    """Flatten arrays of keys and array concatenations from existing declarations."""
    if expr.startswith("[") and "]" in expr:
        items, tail = expr[1:].split("]", 1)
        for key in items.split(","):
            if key.strip():
                yield owner, key.strip()
        for group in tail.split("+"):
            if not group.strip():
                continue
            target = group.strip() if "." in group else owner + "." + group.strip()
            if target not in groups or target in seen:
                yield owner, target
            else:
                yield from _swift_items(groups[target], target.rsplit(".", 1)[0], groups, seen | {target})
    else:
        yield owner, expr


def _swift_key_prefixes(rows):
    """Trace key builders in their lexical scope, including keys passed by compactMap."""
    rows = list(rows)
    # A route joins two symbolic URL components. Do not accept arbitrary calls or
    # copy literal URLs from a source expression into the graph.
    component = r'[\w.]+(?:\s*\+\s*"/"\s*\+\s*[\w.]+)?'
    for kind, text, line, owner, method in rows:
        if kind != "function_declaration" or "forKey:" not in text:
            continue
        for helper, param, prefix, suffix in re.findall(
                r'func (\w+)\(_ (\w+): String\) -> String \{\s*"([\w.-]+)\."\s*\+\s*([^{}]*)\}', text):
            known = suffix.strip() == f"Data(SHA256.hash(data: Data({param}.utf8))).base64EncodedString()"
            end = line + text.count("\n")
            local = [(k, value, n) for k, value, n, cls, fn in rows
                     if cls == owner and fn == method and line <= n <= end]
            recipe = re.compile(helper + r'\((' + component + r')\)')
            derived = {}
            for k, value, n in local:
                if (k == "property_declaration" and (var := re.fullmatch(r'let (\w+) = (.+)', value))
                        and (arg := recipe.fullmatch(var[2]))):
                    derived[var[1]] = arg[1], n
            for name in re.findall(r'(?m)^\s*var (\w+) = \w+\s*$', text):
                assigned = re.findall(r'(?m)^\s*(?:var )?' + name + r' = ([^\n]+)', text)
                if not assigned or not all(value.strip() in derived for value in assigned):
                    continue
                scopes = {derived[value.strip()] for value in assigned}
                # A local helper also receives every element of a mapped array.
                # Keep these alternatives out of the direct write through name.
                mapped: defaultdict[str, set[tuple[str, int]]] = defaultdict(set)
                for k, value, n in local:
                    if k != "call_expression" or not (callback := re.fullmatch(r'\[([^\]]+)\]\.compactMap\((\w+)\)', value)):
                        continue
                    for item in callback[1].split(","):
                        if item.strip() in derived:
                            mapped[callback[2]].add(derived[item.strip()])
                        elif arg := recipe.fullmatch(item.strip()):
                            mapped[callback[2]].add((arg[1], n))
                        elif item.strip():
                            mapped[callback[2]].add(("", n))
                for i in range(line, end + 1):
                    yield (owner, name, i), (prefix, owner + "." + helper, known, scopes, mapped)


def _swift_defaults(defaults: Iterable[tuple[tuple[str, int, str], str, Iterable[str], str]], keys, groups, builders, prefixes):
    for site, owner, expressions, action in defaults:
        read = action not in ("set", "removeObject")
        for expression in expressions:
            for scope, key in _swift_items(expression, owner, groups):
                key = key.removeprefix("Self.")
                if literal := _LITERAL.fullmatch(key):
                    yield _edge("iOS", *site, "UserDefaults." + literal[1], action, read)
                    continue
                namespace = scope
                while True:
                    choices = keys.get(key if "." in key else namespace + "." + key, ())
                    if choices or "." not in namespace or "." in key:
                        break
                    namespace = namespace.rsplit(".", 1)[0]
                if computed := prefixes.get((site[0], scope, key, site[1])):
                    prefix, helper, known, scopes, mapped = computed
                    runtime = f"The suffix hashes the runtime scope passed to {helper}." if known else None
                    store = "UserDefaults." + prefix
                    yield from _keyed("iOS", site, store, action, read, None, "key", "{" + helper + "(…)}", runtime)
                    if known:
                        method = site[2].rsplit(".", 1)[-1]
                        for selector, line in sorted(scopes | mapped.get(method, set())):
                            if not selector:
                                edge = _edge("iOS", *site, "UserDefaults.mapped key", action, read, False)
                                edge["effect"] += f" (unknown input to {method} at {site[0]}:{line})"
                                yield edge
                                continue
                            name = f"{store}.{{{helper}({selector})}}"
                            edge = _edge("iOS", *site, name, action, read)
                            edge["runtime"] = f"The suffix hashes {selector} at {site[0]}:{line}. The URL depends on the request."
                            yield edge
                elif len(choices) == 1:
                    yield _edge("iOS", *site, "UserDefaults." + next(iter(choices)), action, read)
                else:
                    recipe = _family(key, scope, scope, {}, builders)
                    yield _edge("iOS", *site, "UserDefaults." + recipe, action, read, False)


def _key_types(root, platform, nodes, flags=None):
    """Use enum declarations from this tree only, never device state or an ID catalog."""
    if platform == "Android":
        model_dir = root / "chronicle-models/src/main/kotlin"
        paths = [p for p in model_dir.rglob("*.kt") if "enum class " in p.read_text()]
        sources = ast_nodes(root, paths, "Kotlin", ["class_declaration", "enum_entry"])
    else:
        sources = nodes
    declarations = {}
    cases: defaultdict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
    unknown = set()
    for path, rows in sources.items():
        for kind, text, line, owner, _ in _sites(path, rows):
            if kind == "class_declaration" and re.search(
                    r'\benum\s+(?:class \w+\s*\{\s*\w+(?:\s*,\s*\w+)*,?\s*}$'
                    r'|class\s+\w+\(\s*(?:@\w+:\w+\s+)?(?:public|override)?\s*val id:\s*String'
                    r'|\w+\s*:\s*String\b)', text):
                if owner in declarations:
                    unknown.add(owner)
                declarations[owner] = f"{path.relative_to(root)}:{line}"
                if flags is not None:
                    for field, flag in re.findall(
                            r'val (\w+): Set<\w+> = entries\.filterTo\(LinkedHashSet\(\)\) \{ it\.(\w+) }', text):
                        flags[owner, field] = flags.setdefault((owner, flag), {})
            elif kind == "enum_entry" and owner in declarations:
                if platform == "Android" and re.fullmatch(r'\w+', text):
                    cases[owner][text] = text, f"{path.relative_to(root)}:{line}"
                    continue
                member = re.match(r'(?:case\s+(\w+)\s*=\s*|(\w+)\(\s*(?:id\s*=\s*)?)"([\w.-]+)"', text)
                if not member:
                    unknown.add(owner)
                    continue
                cases[owner][member[1] or member[2]] = member[3], f"{path.relative_to(root)}:{line}"
                if flags is not None:
                    for flag, value in re.findall(r'(?m)^\s*(\w+)\s*=\s*(true|false)\s*,', text):
                        flags.setdefault((owner, flag), {})[member[2]] = value == "true"
    return {k: (declarations[k], values) for k, values in cases.items() if k not in unknown}


def _id_translations(root, nodes, enums, legacy=None, resolver_maps=None):
    """String-to-enum maps used by a current-ID-or-legacy-ID resolver."""
    mapping, resolvers = {}, {}
    for path, data in nodes.items():
        for kind, text, line, owner, method in _sites(path, data):
            if kind == "property_declaration" and (table := re.search(
                    r'\bval\s+(\w+):\s*Map<String,\s*(\w+)>\s*=\s*(?:linkedMapOf|mapOf)\((.*)\)$', text, re.DOTALL)):
                cases = enums.get(table[2], (None, {}))[1]
                ids = {value: (value, source) for value, source in cases.values()}
                for pair in table[3].split(","):
                    if not pair.strip():
                        continue
                    entry = re.fullmatch(r'\s*"([\w.-]+)"\s+to\s+' + table[2] + r'\.(\w+)\s*', pair)
                    if not entry or entry[2] not in cases:
                        break
                    value, location = cases[entry[2]]
                    ids.setdefault(entry[1], (value, f"{path.relative_to(root)}:{line} and {location}"))
                else:
                    mapping[path, owner, table[1], table[2]] = ids
                    if legacy is not None:
                        current = {value for value, _ in cases.values()}
                        legacy[owner + "." + table[1]] = [(key, f"{path.relative_to(root)}:{line}")
                                                         for key in ids if key not in current]
            elif kind == "function_declaration" and (access := re.search(
                    r'\bfun \w+\((\w+): String\): (\w+)\? = \2\.fromIdOrNull\(\1\) \?: (\w+)\[\1\]$', text)):
                resolvers[owner, method] = path, owner, access[3], access[2]
    if resolver_maps is not None:
        resolver_maps.update({fn: key[1] + "." + key[2] for fn, key in resolvers.items() if key in mapping})
    return {fn: mapping[key] for fn, key in resolvers.items() if key in mapping}


def _literal_inputs(rows, source, translations):
    """Follow a private helper's sole call from a literal list, including mapped IDs."""
    lists, loops, functions, aliases = {}, {}, {}, {}
    calls: defaultdict[tuple[str, str], list[str]] = defaultdict(list)
    for kind, text, line, owner, method in rows:
        if kind == "property_declaration":
            if group := re.fullmatch(r'private val (\w+) = listOf\(([^()]+)\)', text):
                items = [_NAME.fullmatch(v.strip()) for v in group[2].split(",") if v.strip()]
                if items and all(items):
                    lists[owner, group[1]] = [(v[1], f"{source}:{line}") for v in items if v]
            if mapped := re.fullmatch(r'val (\w+) = (\w+)\.(\w+)\((\w+)\)', text):
                aliases[owner, method, mapped[1] + ".id"] = mapped[4], translations.get((mapped[2], mapped[3]), {})
        elif kind == "call_expression":
            if loop := re.fullmatch(r'(\w+)\.forEach\s*\{\s*(\w+)\s*->\s*(\w+)\(([\w, ]+)\)\s*\}', text):
                loops[owner, loop[3]] = loop[1], loop[2], [a.strip() for a in loop[4].split(",")]
            elif call := re.match(r'(\w+)\(', text):
                calls[owner, call[1]].append(text)
        elif kind == "function_declaration" and (fun := re.match(r'private fun \w+\(([^()]+)\)', text)):
            functions[owner, method] = [s.split(":")[0].strip() for s in fun[1].split(",")]
    values = {}
    for (owner, method), (collection, arg, args) in loops.items():
        if len(calls[owner, method]) == 1 and (owner, collection) in lists:
            for param, value in zip(functions.get((owner, method), ()), args):
                if value == arg:
                    values[owner, method, param] = lists[owner, collection]
    for (owner, method, alias), (arg, lookup) in aliases.items():
        source_ids = values.get((owner, method, arg))
        if source_ids and all(key in lookup for key, _ in source_ids):
            values[owner, method, alias] = [lookup[key] for key, _ in source_ids]
    return values


def _key_context(rows, enums):
    """Record lexical scopes of actual enumeration separately from open parameters."""
    bounded, types, subsets, recipes = {}, {}, {}, {}
    iterators = {(owner, method): m[1] for kind, text, _, owner, method in rows if kind == "function_declaration"
                 and (m := re.search(r'\)\s*:\s*(?:Set|List)<(\w+)>', text)) and m[1] in enums}
    for kind, text, line, owner, method in rows:
        if kind == "function_declaration" and (fn := _FUNCTION.search(text)):
            signature = text[fn.end():].split(")", 1)[0]
            for arg, name in re.findall(r'\b(\w+)\s*:\s*Map<(\w+),', signature):
                if name in enums:
                    for var in re.findall(r'\b' + arg + r'\.forEach\s*\{\s*\((\w+),', text):
                        types[owner, method, var] = name
            for arg, name in re.findall(r'\b(\w+)\s*:\s*(?:(?:Set|List|Collection)<)?(\w+)', signature):
                if name in enums:
                    types[owner, method, arg] = name
                    if re.search(r'\b' + arg + r'\.(?:filter|forEach)\b', text):
                        types[owner, method, "it"] = name
                        for var in re.findall(r'\b' + arg + r'\.forEach\s*\{\s*(\w+)\s*->', text):
                            types[owner, method, var] = name
                    if signature.strip().startswith(("_ " + arg, arg)) and re.search(
                            r'\b' + arg + r'\.(?:rawValue|id)\b', text):
                        recipes[owner, method] = name
        elif kind == "property_declaration" and (group := re.search(r'\bval\s+(\w+)\s*=\s*setOf\(([^()]+)\)', text)):
            literal = [item.strip().split(".") for item in group[2].split(",")]
            if all(len(item) == 2 and item[0] == literal[0][0] for item in literal):
                subsets[owner, group[1]] = (literal[0][0], [item[1] for item in literal])
        elif kind in ("call_expression", "for_statement"):
            candidate: tuple[str, str, list[str] | None] | None = None
            if loop := re.match(r"for\s+(\w+)\s+in\s+(\w+)\.allCases\s*\{", text):
                candidate = loop[2], loop[1], None
            elif loop := re.match(r'for\s*\((\w+)\s+in\s+listOf\(([^()]+)\)\)', text):
                items = [value.strip().split(".") for value in loop[2].split(",") if value.strip()]
                if items and all(len(x) == 2 and x[0] == items[0][0] for x in items):
                    candidate = items[0][0], loop[1], [x[1] for x in items]
            elif loop := re.match(r'(\w+)\.entries\.(?:associateWith|forEach)\s*\{\s*(\w+)\s*->', text):
                candidate = loop[1], loop[2], None
            elif loop := re.match(r'(\w+)\.values\(\)\.filter\s*\{', text):
                candidate = loop[1], "it", None
                if alias := re.search(r'\.forEach\s*\{\s*(\w+)\s*->', text):
                    candidate = loop[1], alias[1], None
            elif loop := re.match(r'(\w+)\(\)\.forEach\s*\{', text):
                if (owner, loop[1]) in iterators:
                    types[owner, method, "it"] = iterators[owner, loop[1]]
            elif loop := re.match(r'(\w+)\s*\.(?:filterTo\(|map\s*\{)', text):
                subset = subsets.get((owner, loop[1]))
                if subset:
                    candidate = subset[0], "it", subset[1]
            if candidate and candidate[0] in enums:
                for i in range(line, line + text.count("\n") + 1):
                    bounded[i, candidate[1]] = candidate[0], candidate[2]
    return bounded, types, recipes


def _enum_keys(root, platform, nodes, edges, enums, closed=None, routes=None):
    """A declaration proves a key family. A loop also proves the possible keys."""
    translations = _id_translations(root, nodes, enums) if platform == "Android" else {}
    contexts, inputs = {}, {}
    for edge in edges:
        side = "from" if edge["from"].startswith("Unresolved: ") else "to"
        target = edge[side]
        match = re.search(r'\{(\w+(?:\.\w+)?)(?:\.(rawValue|id|name))\}|\{(\w+)\}', target)
        if edge["kind"] != "unresolved" or not match:
            yield edge
            continue
        # Never promote a partly substituted key to an exact dependency.
        if "{" in target.replace(match[0], ""):
            yield edge
            continue
        file = root / edge["file"]
        if file not in contexts:
            rows = list(_sites(file, nodes[file]))
            contexts[file] = _key_context(rows, enums)
            inputs[file] = _literal_inputs(rows, edge["file"], translations) if platform == "Android" else {}
        bounded, types, recipes = contexts[file]
        operation = edge["to" if side == "from" else "from"]
        owner, _, method = operation.rsplit("/", 1)[-1].rpartition(".")
        argument = owner, method, match[0][1:-1]
        if values := inputs[file].get(argument) or (routes and routes.get(argument)):
            for value, location in sorted(values):
                state = target.removeprefix("Unresolved: ").replace(match[0], value)
                verb = "Opens " if edge["when"] == "getSharedPreferences" else "Reads " if side == "from" else "Writes "
                yield {**edge, side: state, "effect": verb + state + f" (possible ID from {location})",
                       "kind": "read" if side == "from" else "write"}
            continue
        if not match[2] or not enums:
            yield edge
            continue
        enum, members = bounded.get((edge["line"], match[1]), (None, None))
        evidence = ""
        if not enum and match[2] == "name":
            enum = types.get((owner, method, match[1]))
        if not enum and closed and (info := closed.get((owner, method, match[1], edge["line"]))
                                    or closed.get((owner, method, match[1]))):
            enum, members, provenance = info
            members = sorted(members)
            evidence = f", runtime selection via {provenance}"
        if enum:
            cases = enums[enum][1]
            names = list(cases) if members is None else members
            if names and all(k in cases for k in names):
                read = side == "from"
                for name in names:
                    value, location = cases[name]
                    if match[2] == "name":
                        value = name
                    state = target.removeprefix("Unresolved: ").replace(match[0], value)
                    verb = "Opens " if edge["when"] == "getSharedPreferences" else "Reads " if read else "Writes "
                    effect = verb + state + f" (possible key from {enum}.{name}, {location}{evidence})"
                    yield {**edge, side: state, "effect": effect, "kind": "read" if read else "write"}
                continue
        enum = types.get((owner, method, match[1]))
        if not enum:
            # The recipe's parameter may be named differently from its caller's argument.
            line = file.read_text().splitlines()[edge["line"] - 1]
            candidates = {recipes.get((namespace or owner, fn)) for namespace, fn in re.findall(
                r'(?:(\w+)\.)?(\w+)\(', line)}
            candidates.discard(None)
            if len(candidates) == 1:
                enum = next(iter(candidates))
        if enum in enums:
            family = target.replace(match[0], "{" + enum + "." + match[2] + "}")
            verb = "Reads " if side == "from" else "Writes "
            yield {**edge, side: family, "effect": verb + family + f" (runtime choice from {enums[enum][0]})"}
        else:
            yield edge


def _selector_sources(root, paths, nodes):
    """Index declarations for computed preference keys, without evaluating key material."""
    extra = [p for p in paths if p not in nodes and re.search(
        r'data class \w+|fun \w+\([^()]*\): \w+\? \{', p.read_text())]
    kinds = ["class_declaration", "object_declaration", "function_declaration", "import_header"]
    fields: defaultdict[str, set[str]] = defaultdict(set)
    codes, digests, returns = {}, {}, {}
    definitions = {}
    # For an enum's .name in a hash input we can bound this component even
    # though the remaining fields still prevent a concrete stored identifier.
    enums = {}
    for path, data in nodes.items():
        package = next((n["text"].split()[-1] for n in data if n["ruleId"] == "package_header"), None)
        for node in data:
            if package and node["ruleId"] == "class_declaration":
                enum = re.fullmatch(r'enum class (\w+)\s*\{\s*(\w+(?:\s*,\s*\w+)*,?)\s*}', node["text"])
                if enum:
                    line = node["range"]["start"]["line"] + 1
                    options = ", ".join(re.findall(r'\w+', enum[2]))
                    enums[package + "." + enum[1]] = f"{enum[1]} ({options}) at {path.relative_to(root)}:{line}"
    for path, data in (nodes | ast_nodes(root, extra, "Kotlin", kinds)).items():
        imports = {n["text"].split()[-1] for n in data if n["ruleId"] == "import_header"}
        declared = {}
        for kind, text, line, owner, method in _sites(path, data):
            if kind == "class_declaration" and re.search(r'\bdata class \w+', text):
                declared[owner] = dict(re.findall(r'\bval (\w+)\s*:\s*(\w+)', text.split(") {", 1)[0]))
                fields[owner].update(declared[owner])
                for member in re.finditer(r'\bval (\w+)\s*:\s*(\w+)', text.split(") {", 1)[0]):
                    location = line + text.count("\n", 0, member.start())
                    definitions[owner, member[1]] = f"{path.relative_to(root)}:{location}"
            if kind != "function_declaration":
                continue
            source = f"{path.relative_to(root)}:{line}"
            if builder := re.search(r'fun \w+\(\): Int = "([^"\n]+)"\.hashCode\(\)$', text):
                components = re.findall(r'\$(?:\{(\w+)(\.name)?}|(\w+))', builder[1])
                parts = [name or bare for name, _, bare in components]
                if parts and len(parts) == builder[1].count("$") and set(parts) <= fields[owner]:
                    evidence = [f"inputs {', '.join(parts)}"]
                    for name, attr, _ in components:
                        cls = declared.get(owner, {}).get(name)
                        if attr and cls:
                            evidence.extend(enums[key] for key in sorted(imports & enums.keys()) if key.endswith("." + cls))
                    codes[owner, method] = source + " via " + " and ".join(evidence)
            elif digest := re.search(r'fun \w+\((\w+): (\w+)\): String = MessageDigest\.getInstance\(', text):
                parts = re.findall(r'\$\{' + digest[1] + r'\.(\w+)\}', text)
                if parts and len(parts) == text.count("$") and ".digest(" in text:
                    digests[owner + "." + method] = digest[2], set(parts), source
            elif factory := re.search(r'\): (\w+)\? \{[^{}]*return \1\("(\$\w+:\$\w+)"', text):
                # Trace a two-part constructor argument only through immutable values.
                parameters = re.findall(r'\b(\w+):\s*\w+', text.split(")", 1)[0])
                assignments = dict(re.findall(r'\bval (\w+) = (\w+\.\w+(?:\[\w+\])?) \?: return null', text))
                components = [assignments.get(part) for part in re.findall(r'\$(\w+)', factory[2])]
                returns[owner, method] = factory[1], parameters, components, source
    return fields, codes, digests, returns, definitions


def _preference_bindings(rows, handles, aliases, sources):
    """Bind typed receivers and the store/key arguments passed to private helpers."""
    _, codes, _, returns, definitions = sources
    origins = {}
    params, helpers, calls = {}, {}, defaultdict(list)
    private = set()
    symbols: defaultdict[tuple[str, str, str], set[str]] = defaultdict(set)
    for kind, text, _, owner, method in rows:
        if kind == "function_declaration" and (fn := _FUNCTION.search(text)):
            args = re.findall(r'\b(\w+):\s*(\w+)', text[fn.end():].split(")", 1)[0])
            params[owner, method] = args
            if text.startswith("private fun "):
                private.add((owner, method))
                if {"SharedPreferences", "String"} <= {t for _, t in args}:
                    helpers[owner, method] = args
            for name, type_name in args:
                symbols[owner, method, name].add(type_name)
        elif kind == "property_declaration" and (prop := re.match(r'val (\w+) = (\w+)\.(\w+)\(', text)):
            receiver = aliases.get((owner, method, prop[2]), {prop[2]})
            for cls in receiver:
                if (cls, prop[3]) in returns:
                    result, parameters, components, location = returns[cls, prop[3]]
                    symbols[owner, method, prop[1]].add(result)
                    arguments = text[prop.end():].split(")", 1)[0].split(",")
                    if all(components):
                        terms = ":".join(components)
                        for label, item in zip(parameters, arguments):
                            if re.fullmatch(r'\w+\.\w+', item.strip()):
                                terms = terms.replace(f"[{label}]", f"[{item.strip()}]")
                        first = next((k for scope, k in definitions if scope == result), None)
                        origins[owner, method, prop[1], first] = f"{cls}.{prop[3]} builds {terms} at {location}"
        elif kind == "call_expression" and (call := re.match(r'(\w+)\(', text)):
            args_text = re.match(r'\w+\(([\w.,?()\s]*)\)(?=\.|$)', text)
            actual_args = [item.strip() for item in args_text[1].split(",")] if args_text else []
            calls[owner, call[1]].append((method, actual_args))
    # Use a derived integer selector only when a direct caller supplied that
    # typed builder in this argument slot. Other values of the same type do not count.
    selectors = defaultdict(set)
    for (owner, method), arguments in params.items():
        for caller, actual in calls[owner, method]:
            for (arg, type_name), value in zip(arguments, actual):
                if type_name == "Int" and (builder := re.fullmatch(r'(\w+)\.(\w+)\(\)', value)):
                    for cls in symbols[owner, caller, builder[1]]:
                        if (cls, builder[2]) in codes:
                            selectors[owner, method, arg].add((cls, builder[2]))
        if (owner, method) not in helpers or len(calls[owner, method]) != 1:
            continue
        (caller, actual), = calls[owner, method]
        for (arg, type_name), value in zip(arguments, actual):
            if type_name == "SharedPreferences":
                handles[owner, method, arg].update(handles[owner, caller, value])
            elif type_name == "String":
                aliases[owner, method, arg].update(aliases[owner, caller, value])

    def inputs(owner, method, arg, seen=frozenset()):
        if (owner, method) not in private or method in seen or not calls.get((owner, method)):
            yield ""
            return
        for i, (param, typ) in enumerate(params[owner, method]):
            if param != arg or typ != "String":
                continue
            for caller, actual in calls[owner, method]:
                value = actual[i] if len(actual) > i else ""
                if (value, "String") in params.get((owner, caller), ()):
                    yield from inputs(owner, caller, value, seen | {method})
                else:
                    yield value

    return symbols, selectors, origins, inputs


def _typed_selector(sources, symbols, selectors, origins, owner, method, argument, recipe, value):
    """Require a declaration-backed selector for each runtime component."""
    fields, codes, digests, _, definitions = sources

    def typed(name):
        choices = symbols.get((owner, method, name), ())
        return next(iter(choices)) if len(choices) == 1 else None

    if (digest := re.fullmatch(r'(\w+\.\w+)\((\w+)\)', argument)) and digest[1] in digests:
        cls, members, source = digests[digest[1]]
        if typed(digest[2]) == cls and members <= fields[cls]:
            return recipe, f"The key depends on {cls} fields {', '.join(sorted(members))} used by {digest[1]} at {source}."
    if string := re.fullmatch(r'(\w+)(?:\.(\w+)\(\))?\.toString\(\)', value):
        if string[2]:
            builder: tuple[str, str] | None = (typed(string[1]), string[2])
        else:
            candidates = selectors.get((owner, method, string[1]), ())
            builder = next(iter(candidates)) if len(candidates) == 1 else None
        token = "{" + (string[2] or string[1]) + "}"
        if builder and builder in codes and token in recipe and "{" not in recipe.replace(token, ""):
            label = ".".join(builder) + "()"
            return recipe.replace(token, "{" + label + "}"), f"The identifier depends on a runtime value supplied by callers such as {label} at {codes[builder]}."
    # Field selectors come from a direct template or a verified single-argument template builder.
    if argument.startswith('"') or re.fullmatch(r'\w+\(\w+\)', value):
        resolved = recipe
        details = []
        for receiver, member in re.findall(r'\{(\w+)\.(\w+)\}', recipe):
            cls = typed(receiver)
            if not cls or member not in fields[cls]:
                return recipe, None
            details.append(f"{cls}.{member} at {definitions[cls, member]}")
            if origin := origins.get((owner, method, receiver, member)):
                details.append(origin)
            resolved = resolved.replace("{" + receiver + "." + member + "}", "{" + cls + "." + member + "}")
        if resolved != recipe and "{" not in re.sub(r'\{\w+\.\w+\}', "", resolved):
            return resolved, "The key uses device-specific values from " + ", ".join(details) + "."
    return recipe, None


def _encrypted_providers(nodes, packages, imports, constants):
    """Follow the named file passed through a cached SharedPreferences factory."""
    providers = {}
    for path, rows in nodes.items():
        if "androidx.security.crypto.EncryptedSharedPreferences" not in imports[path]:
            continue
        functions, calls = {}, defaultdict(list)
        for kind, text, _, owner, method in _sites(path, rows):
            if kind == "function_declaration" and re.search(r'\):\s*SharedPreferences\s*\{', text):
                functions[owner, method] = text
            elif kind == "call_expression":
                calls[owner, method].append(text)
        for (owner, method), body in functions.items():
            arg = re.search(r'\(\w+: Context,\s*(\w+): String\)', body)
            if not arg or not any(re.match(r'EncryptedSharedPreferences\.create\(\s*\w+,\s*' + arg[1] + r'\s*,', call)
                                  for call in calls[owner, method]):
                continue
            for (cls, wrapper), code in functions.items():
                if cls != owner or not re.search(r'\(\w+: Context\)', code):
                    continue
                supplied = {m[1] for call in calls[cls, wrapper]
                            if (m := re.fullmatch(method + r'\(\w+,\s*([^\n]*)\)', call))}
                if supplied:
                    literal = _constant(constants, owner, next(iter(supplied)), path.stem) if len(supplied) == 1 else None
                    providers[packages[path], owner, wrapper] = f'"{literal}"' if literal else f"{owner}.{wrapper}()"
    return providers


def _filtered_ids(root, nodes, enums, flags):
    """An ID set filtered twice by declared enum flags, with no guessed defaults."""
    subsets = {}
    for path, data in nodes.items():
        for kind, text, line, owner, _ in _sites(path, data):
            if kind != "property_declaration" or not (match := re.search(
                    r'\bval (\w+): Set<(\w+)>\s*=\s*\2\.(\w+)\.filterTo\(LinkedHashSet\(\)\) \{ it\.(\w+) }$', text)):
                continue
            cases = enums.get(match[2], (None, {}))[1]
            first, second = (flags.get((match[2], flag), {}) for flag in match.group(3, 4))
            if cases and cases.keys() == first.keys() == second.keys():
                subsets[owner + "." + match[1]] = [
                    (value, f"{path.relative_to(root)}:{line} and {location}")
                    for name, (value, location) in cases.items() if first[name] and second[name]]
    return subsets


def _editor_keys(arguments, key, caller, constants, file_owner, aliases, subsets):
    """Bind a private Editor extension's key only in its invoking loop."""
    owner, method, line, iteration = caller
    param, *tail = re.split(r"\s*\+\s*", key)
    argument = arguments.get(param)
    if argument is None:
        yield None, "{" + param + "}", None, ""
        return
    suffix = _constant(constants, file_owner, tail[0], file_owner) if len(tail) == 1 else ""
    if suffix is None or len(tail) > 1:
        yield None, "{" + key + "}", None, ""
        return
    if argument == iteration[0]:
        source = iteration[1]
        assigned = aliases.get((owner, method, source), ())
        if len(assigned) == 1 and re.fullmatch(r'\w+\.all', next(iter(assigned))):
            yield None, "{" + source + ".key}" + suffix, f"Keys copied from {next(iter(assigned))} in {method} at line {line}.", ""
            return
    if joined := re.fullmatch(r'(\w+)\s*\+\s*it', argument):
        head = _constant(constants, owner, joined[1], file_owner)
        previous = aliases.get((owner, method, iteration[1]), ()) if iteration[0] == "it" else ()
        if head and len(previous) == 1:
            assigned = next(iter(previous))
            selected = re.fullmatch(r'\w+\.filter \{ it in (\w+\.\w+) }\.map \{ it\.id }\.toSet\(\)', assigned)
            if selected and (ids := subsets.get(selected[1])):
                for value, location in ids:
                    yield head + value + suffix, "", None, " selected from " + location
                return
            if stored := re.fullmatch(r'\w+\.getStringSet\((\w+), emptySet\(\)\)\.orEmpty\(\)', assigned):
                stored_key = _constant(constants, owner, stored[1], file_owner)
                if stored_key:
                    yield None, head + "{" + stored_key + "}" + suffix, f"Historical IDs from {stored_key} in {method} at line {line}.", ""
                    return
        if head:
            yield None, head + "{it}" + suffix, None, ""
            return
    value = _constant(constants, owner, argument, file_owner)
    yield (value + suffix if value else None), _family(argument, owner, file_owner, constants, {}) + suffix, None, ""


def _string_items(expression):
    group = re.fullmatch(r'(?:listOf|setOf)\((.*)\)', expression, re.DOTALL)
    if group:
        values = [re.fullmatch(r'"([\w.:-]*)"', part.strip()) for part in group[1].split(",") if part.strip()]
        if values and all(values):
            return [item[1] for item in values if item]
    return []


def _migration_names(body, prefs, selector, lists, constants, owner, stem, translations, legacy, resolver_maps):
    """Only expand the guarded prefix rewrite when its lookup and filter use the same map."""
    chain = re.search(
        r'val (?P<entries>\w+) = ' + prefs + r'\.all\s*'
        r'val (?P<editor>\w+) = ' + prefs + r'\.edit\(\)\s*var \w+ = false\s*'
        r'(?P=entries)\.forEach\s*\{\s*\((?P<key>\w+), \w+\) ->\s*'
        r'val (?P<head>\w+) = ' + selector + r'\.firstOrNull \{ (?P=key)\.startsWith\(it\) } \?: return@forEach\s*'
        r'val (?P<tail>\w+) = if \((?P=key)\.endsWith\((?P<frame>\w+)\)\) (?P=frame) else ""\s*'
        r'val (?P<id>\w+) = (?P=key)\.removePrefix\((?P=head)\)\.removeSuffix\((?P=tail)\)\s*'
        r'if \(!(?P<map>\w+\.\w+)\.containsKey\((?P=id)\) && (?P=id) !in (?P<dropped>\w+)\) return@forEach\s*'
        r'val (?P<current>\w+) = (?P<cls>\w+)\.(?P<lookup>\w+)\((?P=id)\)\s*'
        r'(?P=editor)\.remove\((?P=key)\)\s*\w+ = true\s*if \((?P=current) == null\) return@forEach\s*'
        r'val (?P<new>\w+) = (?P=head) \+ (?P=current)\.id \+ (?P=tail)\s*'
        r'if \(!(?P=entries)\.containsKey\((?P=new)\)\) (?P=editor)\.(?P<helper>\w+)\((?P=new),', body)
    if not chain:
        return {}
    old, current = chain["map"], chain.group("cls", "lookup")
    suffix = _constant(constants, owner, chain["frame"], stem)
    dropped = lists.get((owner, chain["dropped"]))
    if old != resolver_maps.get(current) or not legacy.get(old) or not suffix or not dropped:
        return {}
    keys = [key for key, _ in legacy[old]]
    updated = sorted({translations[current][key][0] for key in keys})
    return {"key": chain["key"], "editor": chain["editor"], "helper": chain["helper"],
            "old": [*keys, *dropped], "new": updated, "tails": ("", suffix), "location": legacy[old][0][1]}


def _preference_collections(path, file, rows, constants, handles, editors, accesses, extensions, parameters,
                            translations, legacy, resolver_maps):
    """Keep each private helper's preferences and its selector list in the same call frame."""
    functions, lists, callers, shadowed = {}, {}, [], set()
    for kind, text, line, owner, method in _sites(path, rows):
        if kind == "function_declaration" and (params := re.match(
                r'private fun \w+\((\w+): SharedPreferences, (\w+): (?:List|Collection)<String>', text)):
            functions[owner, method] = params[1], params[2], text
        elif kind == "property_declaration" and (prop := re.match(r'private val (\w+) = (.*)', text, re.DOTALL)):
            lists[owner, prop[1]] = _string_items(prop[2])
        elif kind == "property_declaration" and (name := _PROPERTY.search(text)) and method != name[1]:
            shadowed.add((owner, method, name[1]))
        elif kind == "call_expression" and (call := re.match(
                r'(\w+)\((\w+\.getSharedPreferences\((\w+), [\w.]+\)|\w+), ([^\n]+?)\)(?: \{ \w+, \w+ ->|$)', text)):
            callers.append((owner, method, line, call))
    for owner, caller, line, call in callers:
        method, receiver, literal, expression = call.groups()
        if (owner, method) not in functions:
            continue
        prefs, selector, body = functions[owner, method]
        choices = {(literal, False)} if literal else handles[owner, caller, receiver]
        target, device = next(iter(choices)) if len(choices) == 1 else (prefs, False)
        store_name = _constant(constants, owner, target, path.stem) if len(choices) == 1 else None
        store = "SharedPreferences." + ("device." if device else "") + (store_name or "{" + target + "}")
        via = f" via {owner}.{caller} at {file}:{line}"
        selected = [] if (owner, caller, expression) in shadowed else lists.get((owner, expression)) or _string_items(expression)
        stored = re.fullmatch(receiver + r'\.all\.filterValues \{ it is Set<\*> }\.keys', expression) if not literal else None
        loop = re.search(r'\b' + selector + r'\.forEach \{ (\w+) ->', body)
        rewrite = _migration_names(body, prefs, selector, lists, constants, owner, path.stem,
                                   translations, legacy, resolver_maps)
        adapters = {extensions[helper] for editor, helper in re.findall(r'(\w+)\.(\w+)\(', body)
                    if helper in extensions and editors.get((owner, method, editor)) == prefs}
        for site, cls, fn, source, action, key in accesses:
            if cls != owner:
                continue
            evidence = via
            keys: list[str] = []
            if fn == method and editors.get((cls, fn, source), source) == prefs:
                if loop and key == loop[1]:
                    keys = selected
                elif rewrite and key == rewrite["key"] and source == rewrite["editor"] and action == "remove":
                    keys = [start + old + end for start in selected for old in rewrite["old"] for end in rewrite["tails"]]
                    evidence += " using " + rewrite["location"]
            elif source == "thisEditor" and (cls, fn) in adapters:
                if rewrite and extensions.get(rewrite["helper"]) == (cls, fn) and parameters[cls, fn][:1] == [key]:
                    keys = [start + new + end for start in selected for new in rewrite["new"] for end in rewrite["tails"]]
                    evidence += " using " + rewrite["location"]
            else:
                continue
            read = action.startswith("get") or action == "all"
            access = _edge("Android", site[0], site[1], site[2], store, action, read, bool(store_name))
            access["effect"] += evidence
            yield access
            if not store_name or action == "all":
                continue
            if keys:
                for member in keys:
                    edge = _edge("Android", site[0], site[1], site[2], store + "." + member, action, read)
                    edge["effect"] += evidence
                    yield edge
            else:
                runtime = bool(stored and loop and key == loop[1])
                edge = _edge("Android", site[0], site[1], site[2], store + ".{" + selector + "}", action, read, runtime)
                if runtime:
                    edge["runtime"] = "Device keys selected by " + expression + via
                edge["effect"] += via
                yield edge


def _preferences(file, prefix, path, rows, constants, builders, sources, encrypted, translations, subsets, legacy, resolver_maps):
    # A navigation expression ends at the method name, even in chained editor
    # calls. Its byte range gives both the exact action line and its first argument.
    source = path.read_bytes()
    handles, editors, accesses = defaultdict(set), {}, []
    bindings = _foreach(rows, False)
    aliases: defaultdict[tuple[str, str, str], set[str]] = defaultdict(set)
    editor_scopes: list[tuple[int, str]] = []
    inherited, extensions, params, iterations = {}, {}, {}, {}
    invocations = []
    for kind, text, line, owner, method in _sites(path, rows):
        if kind == "class_declaration" and (base := re.match(r'class \w+\([^)]*\)\s*:\s*(\w+)\(', text)):
            inherited[owner] = base[1]
        if kind == "function_declaration" and text.startswith("private fun SharedPreferences.Editor."):
            extensions[method.rsplit(".", 1)[-1]] = owner, method
            params[owner, method] = re.findall(r'(\w+):\s*', text.split(")", 1)[0])
        if kind == "call_expression" and ".forEach" in text:
            # Kotlin's parser may include a preceding line in a parenthesized difference.
            for index, statement in enumerate(text.splitlines(), line):
                if loop := re.fullmatch(r'\s*\((\w+) - \w+\)\.forEach\s*\{\s*([^{}]+?)\s*}', statement):
                    iterations[owner, method, index, loop[2]] = "it", loop[1]
                elif loop := re.fullmatch(r'\s*(\w+)\.forEach\s*\{\s*\((\w+),\s*\w+\)\s*->\s*([^{}]+?)\s*}', statement):
                    iterations[owner, method, index, loop[3]] = loop[2], loop[1]
    for node, (kind, text, line, owner, method) in zip(rows, _sites(path, rows), strict=True):
        if kind in ("property_declaration", "function_declaration"):
            var = _PROPERTY.search(text) if kind == "property_declaration" else _FUNCTION.search(text)
            if not var:
                continue
            rhs = text[var.end():]
            if kind == "property_declaration" and (definition := re.fullmatch(r'\s*=\s*(.+)', rhs)):
                aliases[owner, method, var[1]].add(definition[1])
            if editor := re.match(r'\s*=\s*(\w+)\.edit\(\)', rhs):
                editors[owner, method, var[1]] = editor[1]
            if provider := re.search(r'=\s*[\w.():\s]*\bgetSharedPreferences\s*\(\s*([^,]+),[^()]+\)\s*(?:\.edit\(\))?\s*$', rhs):
                protected = "createDeviceProtectedStorageContext(" in provider[0]
                handles[owner, "" if method == var[1] else method, var[1]].add((provider[1].strip(), protected))
            if ((secure := re.match(r'\s*(?::\s*SharedPreferences)?\s*=\s*(?:try\s*\{\s*)?(\w+\.\w+)\([\w.]+\)(?=\s*(?:$|}|\.edit\(\)))', rhs))
                    and secure[1] in encrypted):
                handles[owner, "" if method == var[1] else method, var[1]].add((encrypted[secure[1]], False))
        if kind == "call_expression":
            if (extensions and (invoke := re.match(r'(\w+)(?:\s*\.\s*\w+\([^()]*\))*\s*\.\s*(\w+)\(', text))
                    and invoke[2] in extensions and (".edit()" in text or (owner, method, invoke[1]) in editors)):
                args_text = text[invoke.end():].removesuffix(")")
                actuals = [a.strip() for a in args_text.split(",")] if re.fullmatch(r'(?:[\w.,+\s]|\(\))*', args_text) else []
                invocations.append((owner, method, invoke[1], invoke[2], line, actuals, text))
            if (method.startswith("SharedPreferences.Editor.") and (bare := re.match(r'(\w+)\(\s*(\w+)', text))
                    and _PREF_ACTION.fullmatch("." + bare[1])):
                site = (file, line, prefix + owner + "." + method)
                accesses.append((site, owner, method, "thisEditor", bare[1], bare[2]))
            span = node["range"]["byteOffset"]
            while editor_scopes and editor_scopes[-1][0] <= span["start"]:
                editor_scopes.pop()
            if scope := re.fullmatch(r'with\((\w+)\.edit\(\)\)\s*\{.*\}', text, re.DOTALL):
                editor_scopes.append((span["end"], scope[1]))
            if scope := re.fullmatch(r'([^{}]+?)\s*\.edit\(\)\.apply\s*\{.*\}', text, re.DOTALL):
                editor_scopes.append((span["end"], scope[1]))
            if (editor_scopes and (implicit := re.match(r'(\w+)\(\s*([^,)]*)', text))
                    and _PREF_ACTION.fullmatch("." + implicit[1]) and implicit[1].startswith(("put", "remove", "clear"))):
                site = (file, line, prefix + owner + "." + method)
                accesses.append((site, owner, method, editor_scopes[-1][1], implicit[1], implicit[2].strip()))
            if bound := re.match(r'(\w+)\.toString\(\)\.let\s*\{', text):
                for lineno in range(line, line + text.count("\n") + 1):
                    aliases[owner, method, f"it:{lineno}"].add(bound[1] + ".toString()")
        if kind != "navigation_expression" or not (match := _PREF_ACTION.search(text)):
            continue
        action = match[1]
        line = node["range"]["end"]["line"] + 1
        tail = source[node["range"]["byteOffset"]["end"]:]
        argument_match = re.match(rb'\s*\(\s*((?:[^,()\n]|\([^()\n]*\))*)', tail)
        if not argument_match and action != "all":
            continue
        arg = argument_match[1].decode().strip() if argument_match else ""
        site = (file, line, prefix + owner + "." + method)
        receiver = text[:match.start()].rstrip()
        if method.startswith("SharedPreferences.Editor.") and re.match(r"(?:remove|put\w+)\(", receiver):
            receiver = "thisEditor"
        accesses.append((site, owner, method, receiver, action, arg))

    for cls, parent in inherited.items():
        for (scope, fn, member), choices in list(handles.items()):
            if scope == parent and not fn:
                handles.setdefault((cls, "", member), choices)
    calls = defaultdict(list)
    literals = _literal_inputs(list(_sites(path, rows)), file, translations) if invocations else {}
    for owner, method, receiver, helper, line, actuals, text in invocations:
        var_name = editors.get((owner, method, receiver), receiver)
        choices = handles[owner, method, var_name] or handles[owner, "", var_name]
        fn = extensions[helper]
        handles[fn + ("thisEditor",)].update(choices)
        if choices:
            arguments = dict(zip(params[fn], actuals))
            iteration = iterations.get((owner, method, line, text), ("", ""))
            calls[fn].append(((owner, method, line, iteration), arguments, var_name, choices))

    symbols, selectors, origins, inputs = _preference_bindings(_sites(path, rows), handles, aliases, sources)
    if b": SharedPreferences," in source:
        yield from _preference_collections(path, file, rows, constants, handles, editors, accesses,
                                          extensions, params, translations, legacy, resolver_maps)
    for site, owner, method, receiver, action, argument in accesses:
        read = action.startswith("get") or action in ("contains", "all")
        if (owner, method) in calls and argument.split("+")[0].strip() in params[owner, method]:
            for caller, args, editor_var, store_choices in calls[owner, method]:
                if receiver != "thisEditor" and args.get(receiver) != editor_var:
                    continue
                if len(store_choices) != 1:
                    yield _edge("Android", *site, "SharedPreferences.dynamic editor key", action, read, False)
                    continue
                expression, protected = next(iter(store_choices))
                store = "SharedPreferences." + ("device." if protected else "")
                store += _constant(constants, caller[0], expression, path.stem) or _family(
                    expression, caller[0], path.stem, constants, builders)
                possibilities = [(store, "")]
                if "{" in store:
                    token = re.fullmatch(r"[^{}]*\{([\w.]+)\}[^{}]*", store)
                    if not token:
                        yield _edge("Android", *site, store, action, read, False)
                        continue
                    values = literals.get((caller[0], caller[1], token[1]))
                    if not values:
                        yield _edge("Android", *site, store, action, read, False)
                        continue
                    possibilities = [(store.replace("{" + token[1] + "}", value), " from " + location) for value, location in values]
                for name, evidence in possibilities:
                    for key, recipe, runtime, source_info in _editor_keys(args, argument, caller, constants, path.stem, aliases, subsets):
                        for edge in _keyed("Android", site, name, action, read, key, "key", recipe, runtime):
                            edge["effect"] += f" via {caller[0]}.{caller[1]} at {file}:{caller[2]}{evidence}"
                            if ("Android." + name) not in (edge["from"], edge["to"]):
                                edge["effect"] += source_info
                            yield edge
            continue
        protected = "createDeviceProtectedStorageContext(" in receiver
        origin = aliases.get((owner, method, receiver.split(".")[0]), ())
        if len(origin) == 1 and next(iter(origin)).endswith(".createDeviceProtectedStorageContext()"):
            protected = True
        if action in ("getSharedPreferences", "deleteSharedPreferences"):
            name = argument
        elif opened := re.search(r'\bgetSharedPreferences\s*\(\s*([^,]+),', receiver):
            name = opened[1].strip()
        elif (secure := re.match(r'(\w+\.\w+)\([\w.]+\)', receiver)) and secure[1] in encrypted:
            name = encrypted[secure[1]]
        elif handle := re.match(r'(?:this\.)?(\w+)(?:\([^()]*\))?(?=\s*\.(?:edit|put\w+|remove|clear)\(|$)', receiver):
            name = editors.get((owner, method, handle[1]), handle[1])
            choices = handles[owner, method, name] or handles[owner, "", name]
            if not choices:
                continue
            name, protected = next(iter(choices)) if len(choices) == 1 else ("", False)
        else:
            continue
        expressions = bindings.get((site[1], name), name)
        for expr in expressions.split(","):
            if not expr.strip():
                continue
            store = _constant(constants, owner, expr.strip(), path.stem)
            if not store:
                recipe = _family(expr.strip(), owner, path.stem, constants, builders)
                if protected:
                    recipe = "device." + recipe
                yield _edge("Android", *site, "SharedPreferences." + recipe, action, read, False)
                continue
            if protected:
                store = "device." + store
            store = "SharedPreferences." + store
            if action == "getSharedPreferences":
                opened = _edge("Android", *site, store, action, True)
                opened["effect"] = "Opens " + opened["from"]
                yield opened
            elif action in ("all", "clear", "deleteSharedPreferences"):
                yield _edge("Android", *site, store, action, read)
            else:
                resource = re.fullmatch(r'\w+\.getString\((R\.string\.\w+)\)', argument)
                key = _constant(constants, owner, resource[1] if resource else argument, path.stem)
                if not key and encrypted:
                    supplied = {_constant(constants, owner, value, path.stem) for value in inputs(owner, method, argument)}
                    for selected in sorted(supplied - {None}):
                        yield from _keyed("Android", site, store, action, read, selected, "key")
                    if supplied and None not in supplied:
                        continue
                recipe = _family(argument, owner, path.stem, constants, builders) if not key else ""
                value = ""
                builder_call = ""
                # Follow a single immutable key binding at this site. Keep all runtime inputs symbolic.
                if not key:
                    if both := re.fullmatch(r'([\w.]+)\s*\+\s*([\w.]+)', argument):
                        head = _constant(constants, owner, both[1], path.stem)
                        suffix = _constant(constants, owner, both[2], path.stem)
                        if head and suffix:
                            key = head + suffix
                        elif head and both[2].endswith(".name"):
                            recipe = head + "{" + both[2] + "}"
                    call_arg = re.fullmatch(r'\w+\((\w+)\)', argument)
                    for token in re.findall(r'\{(\w+)\}', recipe):
                        alias = call_arg[1] if call_arg else token
                        assigned = aliases.get((owner, method, alias if alias != "it" else f"it:{site[1]}"), ())
                        if len(assigned) != 1:
                            continue
                        value = next(iter(assigned))
                        if instance := re.fullmatch(r'(\w+)\((.+)\)', value):
                            builder_call = value
                            recipe = recipe.replace("{" + token + "}", _family(value, owner, path.stem, constants, builders))
                            value = instance[2]
                        if stringified := re.fullmatch(r'(?:[\w.]+\.)?(\w+)(?:\(\))?\.toString\(\)', value):
                            recipe = recipe.replace("{" + token + "}", "{" + stringified[1] + "}")
                runtime = None
                if not key and "{" in recipe:
                    bound_value = value if value.endswith(".toString()") else builder_call
                    recipe, runtime = _typed_selector(sources, symbols, selectors, origins, owner, method,
                                                      argument, recipe, bound_value)
                yield from _keyed("Android", site, store, action, read, key, "key", recipe, runtime)


def _permission_keys(root, nodes):
    """Read the permission registry that actually feeds the status selector."""
    constants, labels, used, selectors, statuses, consumers = {}, {}, set(), {}, {}, []
    for path, data in nodes.items():
        for kind, text, line, owner, method in _sites(path, data):
            if kind == "property_declaration":
                if literal := re.search(r'\bconst val (\w+)(?:: String)?\s*=\s*"([\w.]+)"$', text):
                    constants[owner, literal[1]] = literal[2], f"{path.relative_to(root)}:{line}"
                if label := re.fullmatch(r'val (\w+) = PermissionRequirement\((\w+), (PermissionKind\.\w+)\)', text):
                    labels[owner, label[1]] = label[2], label[3]
            elif kind == "call_expression" and (entry := re.fullmatch(r'put\(\w+\.\w+, listOf\((\w+)\)\)', text)):
                used.add((owner, entry[1]))
            elif kind == "function_declaration":
                if filtered := re.search(r'\.filter \{ it.kind == (PermissionKind\.\w+) \}.*\.map \{ it.permission \}', text, re.DOTALL):
                    selectors[owner, method] = filtered[1]
                if status := re.search(r'val (\w+) = (\w+)\.(\w+)\([^\n]+\)\s*\.filterNot[^\n]*.*?'
                                       r'return (\w+)\(\s*\1,', text, re.DOTALL):
                    statuses[status[4], status[1]] = status[2], status[3]
                if param := re.search(r'\b(\w+): (\w+) = \w+\)', text):
                    for field in re.findall(r'\b' + param[1] + r'\.(\w+)', text):
                        if (re.search(r'\b' + param[1] + r'\.' + field + r'\.any\s*\{\s*\w+\.getBoolean\(it,', text)
                                or re.search(r'val (\w+) = ' + param[1] + r'\.' + field + r'\b.*\1\.forEach \{ putBoolean\(it,', text, re.DOTALL)):
                            consumers.append((owner, method, param[2], field))
    for owner, method, status_type, field in consumers:
        producer = statuses.get((status_type, field))
        if not producer or producer not in selectors:
            continue
        for (scope, item), (name, permission_kind) in labels.items():
            if (scope == producer[0] and (scope, item) in used and permission_kind == selectors[producer]
                    and (scope, name) in constants):
                yield (owner, method, "it"), constants[scope, name]


def _android_routes(root, paths, nodes, enums):
    """Follow when branches and filtered map keys through distribution-specific adapters."""
    sources = [p for p in paths if p not in nodes and re.search(
        r'\b(?:PermissionStatus|internal object|override fun|interface \w+|when\s*\(|\w+\.all\.keys\.filter)', p.read_text())]
    kinds = ["object_declaration", "class_declaration", "function_declaration", "call_expression", "when_expression",
             "property_declaration"]
    nodes.update(ast_nodes(root, sources, "Kotlin", kinds))
    pending, methods, defaults = [], defaultdict(list), set()
    interfaces, local_literals = {}, defaultdict(set)
    legacy: dict[str, list[tuple[str, str]]] = {}
    _id_translations(root, nodes, enums, legacy)
    named = re.compile(r'(\w+\.\w+)\s*\(\s*([\w,\s]+)\)')
    for path, data in nodes.items():
        for kind, text, line, owner, method in _sites(path, data):
            if kind == "object_declaration" and (parent := re.search(r'\bobject \w+\s*:\s*(\w+)', text)):
                interfaces[path, owner] = parent[1]
            elif kind == "call_expression" and (literal := re.fullmatch(r'(\w+)\(([\w,. ]+)\)', text)):
                for index, expression in enumerate(literal[2].split(",")):
                    if qualified := re.fullmatch(r'\s*(\w+)\.(\w+)\s*', expression):
                        case = enums.get(qualified[1], (None, {}))[1].get(qualified[2])
                        if case:
                            local_literals[owner, literal[1], index].add(case)
            elif kind == "function_declaration" and (fn := _FUNCTION.search(text)):
                params, _, tail = text[fn.end():].partition(")")
                if default := re.search(r'(\w+): String = (\w+)\.id\b', params):
                    defaults.add((owner, method, default[1], default[2]))
                args = [arg.split(":")[0].strip() for arg in params.split(",")]
                methods[owner + "." + method].append((args, tail.strip(), interfaces.get((path, owner))))
            elif kind == "when_expression" and (subject := re.match(r'when\s*\((\w+)\)', text)):
                for branch in re.finditer(r'(?m)^\s*((?:\w+\.\w+,\s*)*\w+\.\w+)\s*->\s*(\w+\.\w+)\(([\w, ]+)\)', text):
                    cases = [part.strip().split(".") for part in branch[1].split(",")]
                    values = [enums.get(enum, (None, {}))[1].get(case) for enum, case in cases]
                    args = [arg.strip() for arg in branch[3].split(",")]
                    if all(values) and subject[1] in args:
                        pending.append((branch[2], args.index(subject[1]), values, ".id", len(args)))
            elif kind == "call_expression" and (loop := re.match(
                    r'\w+\.all\.keys\.filter \{ (\w+\.\w+)\.containsKey\(it\) \}\.forEach \{ (\w+) ->\s*'
                    r'(\w+\.\w+)\(([\w, \n]+)\1\.getValue\(\2\)\)', text)):
                alternatives = legacy.get(loop[1])
                args = [arg.strip() for arg in loop[4].split(",")]
                if alternatives and loop[2] in args:
                    pending.append((loop[3], args.index(loop[2]), alternatives, "", len(args)))
    result, seen = defaultdict(set), set()
    for consumer, key in _permission_keys(root, nodes):
        result[consumer].add(key)
    while pending:
        symbol, index, values, suffix, count = pending.pop()
        token = symbol, index, suffix, count, tuple(values)
        if token in seen:
            continue
        seen.add(token)
        owner, method = symbol.split(".")
        for args, tail, interface in methods[symbol]:
            if index >= len(args):
                continue
            arg = args[index]
            result[owner, method, arg + suffix].update(values)
            if suffix:
                result[owner, method, arg + suffix].update(local_literals[owner, method, index])
            if guard := re.fullmatch(r'=\s*if \((\w+) == (\w+)\.id\) (.+?)\s+else (.+)', tail, re.DOTALL):
                # The default argument is the current ID. Only explicit retired
                # keys from the checked map can take the other branch.
                if count < len(args) and (interface, method, guard[1], guard[2]) in defaults:
                    destination = guard[3]
                elif count == len(args) and not suffix and arg == guard[1]:
                    destination = guard[4]
                else:
                    continue
            elif tail.startswith("="):
                destination = tail[1:].strip()
            else:
                continue
            if call := named.fullmatch(destination):
                passed = [var.strip() for var in call[2].split(",")]
                if arg in passed:
                    pending.append((call[1], passed.index(arg), values, suffix, len(passed)))
    return result


def _android_collections(root, nodes, enums, files):
    """Finite alternatives, never evidence that any device actually selected a member."""
    returned = {}
    for path, data in nodes.items():
        for kind, text, line, owner, method in _sites(path, data):
            if (kind == "function_declaration" and (typed := re.search(r'\)\s*:\s*Set<(\w+)>\s*=', text))
                    and typed[1] in enums):
                returned[owner, method] = typed[1], f"{path.relative_to(root)}:{line}"
    for path in sorted(files):
        args, sets = {}, {}
        for kind, text, line, owner, method in _sites(path, nodes[path]):
            location = f"{path.relative_to(root)}:{line}"
            if kind == "function_declaration" and (fn := _FUNCTION.search(text)):
                params = text[fn.end():].split(")", 1)[0]
                for arg, enum in re.findall(r'\b(\w+):\s*Set<(\w+)>', params):
                    if enum in enums:
                        args[owner, method, arg] = enum, location
                # A direct enum parameter constrains all per-ID lookups in a store whose
                # persisted selector is parsed into that same enum on replay.
                for param, enum in re.findall(r'\b(\w+):\s*(\w+)\s*[,)]?', params):
                    if enum in enums and any(cls == owner and t == enum for (cls, _), (t, _) in returned.items()):
                        yield (owner, method, param), (enum, set(enums[enum][1]), location)
            elif kind == "property_declaration" and (value := re.match(
                    r'val (\w+) = runCatching \{ (\w+)\.of\(\w+\)\.(\w+)\(\) \}\s*'
                    r'(?:\.onFailure \{[^{}]*\}\s*)?\.getOrDefault\(emptySet\(\)\)$', text)):
                if (value[2], value[3]) in returned:
                    sets[owner, method, value[1]] = returned[value[2], value[3]]
            if kind != "call_expression":
                continue
            source = None
            if loop := re.match(r'(\w+)\(\)\.forEach\s*\{', text):
                source = returned.get((owner, loop[1]))
                arg = "it"
            elif loop := re.match(r'(\w+)\.flatMap\s*\{\s*(\w+)\s*->', text):
                source = sets.get((owner, method, loop[1]))
                arg = loop[2]
            elif loop := re.match(r'\w+\.filter \{ it\.(\w+) in (\w+) \}\.forEach\s*\{', text):
                source = args.get((owner, method, loop[2]))
                arg = "it." + loop[1]
            elif loop := re.match(r'(\w+)\.(?:filter|forEach)\s*\{\s*(?:(\w+)\s*->)?', text):
                source = args.get((owner, method, loop[1]))
                arg = loop[2] or "it"
            if source:
                enum, evidence = source
                for i in range(line, line + text.count("\n") + 1):
                    yield (owner, method, arg, i), (enum, set(enums[enum][1]), evidence)


def _kotlin_receivers(root, paths, nodes, files, enums, flags):
    """Resolve constructor bindings and inline wrappers, plus filtered enum lists."""
    classes = {owner for path in files for kind, text, _, owner, _ in _sites(path, nodes[path])
               if kind == "class_declaration" and text.startswith("public class ")}
    bindings: dict[tuple[Path, str, str, str], str] = {}
    selectors: dict[str, tuple[str, set[str]]] = {}
    wrappers: dict[str, str] = {}
    if not classes:
        return bindings, selectors, wrappers
    names = re.compile(r"\b(?:" + "|".join(sorted(classes)) + r")\b")
    kinds = ["class_declaration", "object_declaration", "function_declaration", "property_declaration", "call_expression"]
    users = [path for path in paths if names.search(path.read_text())]
    nodes.update(ast_nodes(root, [p for p in users if p not in nodes], "Kotlin", kinds))
    for path in users:
        for kind, text, _, owner, method in _sites(path, nodes[path]):
            if kind == "property_declaration":
                if (typed := re.match(r"val (\w+) = (\w+)\(", text)) and typed[2] in classes:
                    bindings[path, owner, method, typed[1]] = typed[2]
                if filtered := re.search(r'val (\w+): List<(\w+)> = \2\.entries\.filter \{ it\.(\w+) \}', text):
                    cases = flags.get((filtered[2], filtered[3]), {})
                    if cases and cases.keys() == enums.get(filtered[2], ("", {}))[1].keys():
                        selectors[owner + "." + filtered[1]] = filtered[2], {k for k, enabled in cases.items() if enabled}
            elif kind == "function_declaration" and (fn := _FUNCTION.search(text)):
                params = text[fn.end():].split(")", 1)[0]
                for arg, clazz in re.findall(r'\b(\w+):\s*(\w+)\??', params):
                    if clazz in classes:
                        bindings[path, owner, method, arg] = clazz
                        if owner == path.stem and text.startswith("internal inline fun "):
                            wrappers[method] = owner
                            files.add(path)
    return bindings, selectors, wrappers


def _closed_inputs(root, nodes, enums, files, receivers, selectors, wrappers):
    """Trace enum inputs to private helpers and internal static APIs.

    Only accept a set when every observed call supplies an enum literal, a
    bounded loop, or a parameter whose own callers are likewise bounded.
    """
    declarations, spans, duplicates = {}, defaultdict(list), set()
    signatures: defaultdict[str, int] = defaultdict(int)
    for path in sorted(files):
        internal = set()
        for kind, text, line, owner, method in _sites(path, nodes[path]):
            if kind == "object_declaration" and text.startswith("internal object "):
                internal.add(owner)
            if kind != "function_declaration" or not (fn := _FUNCTION.search(text)):
                continue
            signatures[owner + "." + method] += 1
            if not (text.startswith(("private fun ", "static func ")) or owner in internal
                    or owner in receivers.values() or wrappers.get(method) == owner):
                continue
            params = text[fn.end():].split(")", 1)[0].split(",")
            for i, param in enumerate(params):
                typed = re.fullmatch(r'\s*(?:_\s+)?(\w+):\s*(\w+)\s*', param)
                if not typed or typed[2] not in enums:
                    continue
                name = owner + "." + method
                if name in declarations:
                    duplicates.add(name)
                declarations[name] = path, i, typed[2], typed[1]
                spans[path].append((line, line + text.count("\n"), name))
    if not declarations:
        return {}

    arguments: defaultdict[str, list[set[str] | str | None]] = defaultdict(list)
    locations = defaultdict(list)
    owners = re.compile(r'\b(?:' + '|'.join(sorted({name.split(".")[0] for name in declarations})) + r')\b')
    for path, data in nodes.items():
        if path not in files and not owners.search(path.read_text()) and not any(w in path.read_text() for w in wrappers):
            continue
        rows = list(_sites(path, data))
        loops = _key_context(rows, enums)[0]
        guards, branches = {}, {}
        for kind, text, line, owner, method in rows:
            if kind == "property_declaration" and (flag := re.fullmatch(r'let (\w+) = (\w+) == \.(\w+)', text)):
                guards[owner, method, flag[1]] = flag[2], flag[3]
            if (kind == "ternary_expression" and (test := re.match(r'(\w+)\s*\?', text))
                    and (guard := guards.get((owner, method, test[1])))):
                for n in range(line, line + text.count("\n") + 1):
                    branches[n, guard[0]] = guard[1], text
            if kind != "call_expression":
                continue
            if (iteration := re.match(r'(\w+\.\w+)\.forEach\s*\{\s*(\w+)\s*->', text)) and iteration[1] in selectors:
                for n in range(line, line + text.count("\n") + 1):
                    loops[n, iteration[2]] = selectors[iteration[1]]
            if not (call := re.match(r'^(?:(\w+)\??\.)?(\w+)\s*\(', text)):
                continue
            receiver = receivers.get((path, owner, method, call[1]), call[1])
            symbol = (receiver or wrappers.get(call[2], owner)) + "." + call[2]
            if symbol not in declarations:
                continue
            file, index, enum, _ = declarations[symbol]
            if path != file and not call[1] and call[2] not in wrappers:
                continue
            locations[symbol].append(f"{path.relative_to(root)}:{line}")
            args = text[call.end():].split(")", 1)[0].split(",")
            arg = args[index].strip() if len(args) > index else ""
            if case := re.fullmatch(r'(?:' + enum + r')?\.(\w+)', arg):
                arguments[symbol].append({case[1]})
            elif (binding := loops.get((line, arg))) and binding[0] == enum:
                members = set(binding[1] if binding[1] is not None else enums[enum][1])
                if (branch := branches.get((line, arg))) and re.search(r':\s*' + re.escape(text) + r'$', branch[1]):
                    members.discard(branch[0])
                arguments[symbol].append(members)
            else:
                # A local function can close over a parameter of the enclosing helper.
                forwarded = [name for start, end, name in spans[path] if start <= line <= end
                             and declarations[name][2:] == (enum, arg)]
                arguments[symbol].append(forwarded[0] if len(forwarded) == 1 else None)
    bound: dict[tuple[str, str, str], tuple[str, set[str], str]] = {}
    known: dict[str, set[str]] = {}
    for _ in range(len(arguments)):
        previous = len(known)
        for name, values in arguments.items():
            if name in known or name in duplicates or signatures[name] != 1:
                continue
            _, _, enum, param = declarations[name]
            resolved = [known.get(v) if isinstance(v, str) else v for v in values]
            if not all(resolved):
                continue
            cases = {case for group in resolved if group for case in group}
            if not cases <= enums[enum][1].keys():
                continue
            known[name] = cases
            owner, _, method = name.rpartition(".")
            bound[owner, method, param] = enum, cases, ", ".join(sorted(set(locations[name])))
        if len(known) == previous:
            break
    return bound


def _swift_default_collections(root, nodes, enums):
    """Trace an omitted array argument through a generic wrapper to row enum values.

    The wrapper must copy the generic argument's static field, and every element
    must resolve. Supplying any other array leaves the parameter open.
    """
    aliases, fields, collections, wrappers, arrays = {}, {}, {}, {}, {}
    functions, loops = {}, []
    calls = defaultdict(list)
    for path, data in nodes.items():
        for kind, text, line, owner, method in _sites(path, data):
            if kind == "typealias_declaration" and (alias := re.fullmatch(r'typealias (\w+) = ([\w.]+)', text)):
                aliases[alias[1]] = alias[2]
            elif kind == "property_declaration":
                if field := re.fullmatch(r'static let (\w+) = (\w+)\.(\w+)', text):
                    if field[2] in enums:
                        fields[owner, field[1]] = field[2], field[3]
                elif instance := re.fullmatch(r'static let (\w+) = (\w+)<(\w+)>\(\)', text):
                    collections[owner + "." + instance[1]] = instance[2], instance[3]
                elif array := re.fullmatch(r'static var (\w+): \[(\w+)\] \{\s*\[([^\[\]]+)\]\s*\}', text):
                    arrays[owner + "." + array[1]] = array[2], array[3], f"{path.relative_to(root)}:{line}"
            elif kind == "init_declaration" and (wrapper := re.match(
                    r'init<(\w+): \w+>\(_ \w+: (\w+)<\1>\) \{\s*(\w+) = \1\.(\w+)\s*\n', text)):
                wrappers[owner] = wrapper[2], wrapper[3], wrapper[4]
            elif kind == "function_declaration" and (default := re.search(
                    r'(?m)^\s*(\w+): \[(\w+)\] = (\2\.\w+),', text)):
                functions[owner, method, default[1]] = default[2], default[3]
            elif kind == "call_expression" and (call := re.match(r'^(\w+)\.(\w+)\(', text)):
                calls[call[1], call[2]].append(text)
            elif kind == "for_statement" and (loop := re.match(r'for (\w+) in (\w+)\b', text)):
                loops.append((owner, method, loop[1], loop[2], line, text))
    for owner, method, var, param, first, text in loops:
        declaration = functions.get((owner, method, param))
        uses = calls.get((owner, method))
        if not declaration or not uses or any(re.search(r'\b' + param + r'\s*:', call) for call in uses):
            continue
        wrapper_type, source = declaration
        if source not in arrays or arrays[source][0] != wrapper_type or wrapper_type not in wrappers:
            continue
        container, attr, static = wrappers[wrapper_type]
        values = set()
        for item in arrays[source][1].split(","):
            entry = re.fullmatch(r'\s*' + wrapper_type + r'\((\w+\.\w+)\)\s*', item)
            if not entry or entry[1] not in collections:
                break
            actual, row = collections[entry[1]]
            bound = fields.get((aliases.get(row, row), static))
            if actual != container or not bound:
                break
            values.add(bound)
        else:
            if len({value[0] for value in values}) != 1:
                continue
            enum = next(iter(values))[0]
            cases = {value[1] for value in values}
            if not cases <= enums[enum][1].keys():
                continue
            for offset, statement in enumerate(text.splitlines()):
                if re.search(r'\bforKey:\s*\w+\(' + var + r'\.' + attr + r'\)', statement):
                    yield (owner, method, attr, first + offset), (enum, cases, f"{source} at {arrays[source][2]}")


def _kotlin_assignments(root, path, rows, kinds):
    """Disambiguate a cast parsed as continuation of the preceding call.

    A Kotlin statement separator replaces one indentation byte. Accept a new
    parse only for a complete assignment at that offset, with no errors.
    """
    errors = [row for row in rows if row["ruleId"] == "ERROR"]
    if not errors or any(row["text"] != "=" for row in errors):
        return rows
    lines = path.read_bytes().splitlines(keepends=True)
    expected = {}
    for error in errors:
        line = error["range"]["start"]["line"]
        if not line or not re.fullmatch(rb'\s*val \w+\s*=\s*[\w.]+\(.*\)\s*', lines[line - 1]):
            return rows
        statement = lines[line].lstrip()
        if not re.fullmatch(rb'\([\w.]+ as \w+\)\.\w+\s*=\s*(?:\w+|\w+\([\w., ]+\))\s*', statement):
            return rows
        indent = len(lines[line]) - len(statement)
        if not indent or lines[line][indent - 1] != ord(" "):
            return rows
        expected[line] = statement.rstrip().decode()
        lines[line] = lines[line][:indent - 1] + b";" + statement
    retry = ast_nodes_text(root, b"".join(lines).decode(), "Kotlin", [*kinds, "assignment"])
    if any(r["ruleId"] == "ERROR" for r in retry):
        return rows
    recovered = {(r["range"]["start"]["line"], r["text"]) for r in retry if r["ruleId"] == "assignment"}
    return [row for row in retry if row["ruleId"] != "assignment"] if expected.items() <= recovered else rows


def _module(root, platform, paths, nodes, enums, flags):
    swift = platform == "iOS"
    kinds = ["class_declaration", "function_declaration", "property_declaration", "ERROR"]
    if swift:
        kinds += ["init_declaration", "enum_entry", "ternary_expression", "typealias_declaration", "for_statement",
                  "call_expression", "line_string_literal", "multi_line_string_literal"]
    else:
        kinds += ["object_declaration", "annotation", "string_literal", "package_header", "import_header",
                  "call_expression", "for_statement", "enum_entry", "if_expression", "when_expression"]
    files, preference_files = [], []
    for path in paths:
        text = path.read_text()
        if not swift and ("getSharedPreferences" in text or "deleteSharedPreferences" in text):
            preference_files.append(path)
        if _SQL.search(text) or (re.search(r'enum \w+: String|typealias \w+ = \w+\.|SecItem|forKey\s*:|@AppStorage|\bstatic\s+let\s+\w+\s*[:=]', text) if swift
                                 else re.search(r'UploadQueueTable|enum class|\.filterTo\(|Map<String,\s*\w+>\s*=\s*(?:linkedMapOf|mapOf)|getSharedPreferences|deleteSharedPreferences|\bconst\s+val\s+|@(?:Entity|Dao|Insert|Update|Delete|Upsert)\b', text)):
            files.append(path)
    if not paths:
        module = "chronicle-ios" if swift else "chronicle"
        config = root / ".gitmodules"
        lines = config.read_text().splitlines() if config.exists() else []
        line = next((i for i, s in enumerate(lines, 1) if s.strip() == f"path = {module}"), None)
        missing = _edge(platform, ".gitmodules" if line else module, line, module,
                    "source", "Missing mobile sources", False, False)
        missing["effect"] = f"No {platform} sources scanned. Check the submodule."
        yield missing
        return

    nodes.update(ast_nodes(root, files, "Swift" if swift else "Kotlin", kinds))
    if not swift:
        for path, data in nodes.items():
            nodes[path] = _kotlin_assignments(root, path, data, kinds)
    loops = _sql_bindings(nodes) if not swift else defaultdict(dict)
    constants, builders = defaultdict(set), defaultdict(set)
    packages, imports, groups, prefixes = {}, {}, {}, {}
    tables = {}
    entities = defaultdict(set)
    keys = defaultdict(set)
    sql_sites, defaults, inserts = [], [], []
    for path, rows in nodes.items():
        relative = path.relative_to(root)
        prefix = f"{platform}/{relative.parts[1]}/"
        bindings = _foreach(rows, swift)
        if swift:
            inputs = _defaults_inputs(_sites(path, rows))
            for selector, value in _swift_key_prefixes(_sites(path, rows)):
                prefixes[relative.as_posix(), *selector] = value
        else:
            packages[path] = next((n["text"].split()[-1] for n in rows if n["ruleId"] == "package_header"), "")
            imports[path] = [n["text"].split()[-1] for n in rows if n["ruleId"] == "import_header"]
            alias_map = {a[2]: a[1] for n in rows if n["ruleId"] == "import_header"
                         and (a := re.fullmatch(r'import ([\w.]+) as (\w+)', n["text"]))}
        if swift and any("SecItem" in row["text"] for row in rows):
            yield from _keychain(root, relative.as_posix(), prefix, _sites(path, rows))
        for kind, text, line, owner, method in _sites(path, rows):
            operation = prefix + owner + ("." + method if method else "")
            site = (relative.as_posix(), line, operation)
            if kind == "function_declaration" and method:
                recipe = re.search(r'(?:=\s*|\{\s*(?:return\s+)?)("[^"\n]+")\s*\}?\s*$', text)
                if recipe and ("\\" in recipe[1] or "$" in recipe[1]):
                    builders[owner, method].add(recipe[1])
            if kind == "ERROR":
                issue = _edge(platform, *site, "syntax", "Unparsed source", False, False)
                if text == "=" and not swift:
                    source = path.read_text().splitlines()[line - 1]
                    if re.search(r"\([\w.]+ as \w+\)\.\w+\s*=", source):
                        issue["effect"] = "Kotlin parser flagged the assignment after a cast. Storage access is unconfirmed."
                yield issue
            elif kind.endswith("string_literal") and _SQL.search(text):
                for literal in _sql_strings(text, line, owner, method, bindings, loops[path]):
                    sql = _sql(literal)
                    if re.search(r"\bAUTOINCREMENT\b", sql, re.IGNORECASE):
                        tables["sqlite_sequence"] = "sqlite_sequence"
                    for declaration in _DDL.finditer(sql):
                        if sql[declaration.end():].startswith("$"):
                            continue
                        name = declaration[2].strip('"')
                        tables[name.lower()] = name
                    for offset, statement in _statements(sql):
                        consumer = operation
                        if (ddl := _DDL.search(statement)) and ddl[1].upper() == "VIEW" and not statement[ddl.end():].startswith("$"):
                            consumer = platform + "." + ddl[2].strip('"')
                        elif trigger := _TRIGGER.search(statement):
                            if "$" in trigger[1]:
                                location = line + offset + statement.count("\n", 0, trigger.start())
                                yield _edge(platform, site[0], location, operation, "dynamic trigger",
                                            "CREATE TRIGGER", False, False)
                            else:
                                consumer = f"{platform}.trigger.{trigger[1]}"
                        sql_sites.append(((site[0], line + offset, consumer), statement, loops[path].get((line, ""))))
            elif kind == "annotation" and re.match(r'@Entity\b', text):
                match = re.search(r'\btableName\s*=\s*"(\w+)"', text)
                name = owner.split(".")[-1]
                if match or "tableName" not in text:
                    table = match[1] if match else name
                    tables[table.lower()] = table
                    entities[name].add(table)
            elif kind == "function_declaration" and not swift and (mutation := re.match(
                    r'@(?:\w+\.)*(Insert|Delete|Update|Upsert)\b', text)):
                signature = _FUNCTION.search(text)
                if signature:
                    arg = text[signature.end():].split(")")[0]
                    inserts.append((site, mutation[1], arg))
            elif kind == "property_declaration" and not swift:
                if const := re.search(r'\bconst\s+val\s+(\w+)(?:\s*:\s*String)?\s*=\s*("[\w.:-]+"|\w+\s*\+\s*"[\w.:-]+"|[\w.]+)\s*$', text):
                    constants[owner, const[1]].add(alias_map.get(const[2], const[2]))
                    if owner == path.stem and not text.startswith("private "):
                        constants[packages[path], const[1]].add(alias_map.get(const[2], const[2]))
            elif kind == "property_declaration" and swift:
                if key := re.search(r'\bstatic\s+let\s+(\w+)(?:\s*:\s*String)?\s*=\s*"([^"\\\n]+)"\s*$', text):
                    keys[owner + "." + key[1]].add(key[2])
                if group := re.search(r'\bstatic\s+let\s+(\w+)\s*=\s*(\[[^][]*\](?:\s*\+\s*[\w.]+)*)\s*$', text):
                    groups[owner + "." + group[1]] = group[2]
                if prop := re.search(r'@AppStorage\(\s*([^,)]+)', text):
                    defaults.append((site, owner, [prop[1].strip()], "AppStorage"))
            elif swift and kind == "call_expression" and (api := _DEFAULTS.match(text)):
                key = re.match(r'.*\bforKey\s*:\s*(.+?)\s*\)$', text, re.DOTALL)
                if key:
                    expression = key[1].strip()
                    loop = bindings.get((line, expression))
                    values = [loop] if loop else inputs.get((owner, method, expression)) or [expression]
                    defaults.append((site, owner, values, api[1]))

    encrypted = _encrypted_providers(nodes, packages, imports, constants) if not swift else {}
    if encrypted:
        owners = re.compile(r'\b(?:' + '|'.join({cls for _, cls, _ in encrypted}) + r')\.')
        scanned_prefs = set(preference_files)
        extra = [path for path in paths if path not in scanned_prefs and owners.search(path.read_text())]
        new = ast_nodes(root, [p for p in extra if p not in nodes], "Kotlin", kinds)
        for path, rows in new.items():
            packages[path] = next((n["text"].split()[-1] for n in rows if n["ruleId"] == "package_header"), "")
            imports[path] = [n["text"].split()[-1] for n in rows if n["ruleId"] == "import_header"]
        nodes.update(new)
        preference_files.extend(extra)
    if preference_files:
        sources = _selector_sources(root, paths, nodes)
        legacy: dict[str, list[tuple[str, str]]] = {}
        resolver_maps: dict[tuple[str, str], str] = {}
        translations = _id_translations(root, nodes, enums, legacy, resolver_maps)
        subsets = _filtered_ids(root, nodes, enums, flags)
        pref_kinds = ["class_declaration", "object_declaration", "function_declaration",
                      "property_declaration", "navigation_expression", "call_expression"]
        resources = defaultdict(set)
        if encrypted:
            for xml in sorted((root / "chronicle/app/src").glob("*/res/values*/*.xml")):
                if xml.is_symlink() or "<string " not in xml.read_text():
                    continue
                for entry in ET.parse(xml).findall("string"):
                    item = entry.text if entry.get("translatable") == "false" and not len(entry) else None
                    literal = '"' + item + '"' if item and re.fullmatch(r'[\w.:-]+', item) else ""
                    resources[entry.get("name")].add(literal)
        for path, rows in ast_nodes(root, preference_files, "Kotlin", pref_kinds).items():
            relative = path.relative_to(root)
            visible = dict(constants)
            for (namespace, constant), literals in constants.items():
                if namespace == packages[path] or namespace + "." + constant in imports[path]:
                    visible.setdefault((path.stem, constant), literals)
            if relative.parts[1] == "app":
                for resource, values in resources.items():
                    if "" not in values:
                        visible["R.string", resource] = values
            factories = {cls + "." + fn: name for (pkg, cls, fn), name in encrypted.items()
                         if packages[path] == pkg or pkg + "." + cls in imports[path]}
            yield from _preferences(relative.as_posix(), f"Android/{relative.parts[1]}/", path, rows, visible, builders, sources, factories,
                                    translations, subsets, legacy, resolver_maps)
    for (file, line, operation), sql, provenance in sql_sites:
        for verb, raw, read, offset in _references(sql):
            name = raw.strip('"')
            if "$dynamic_" in name:
                name = name.replace("$dynamic_", "{").replace("__", ".") + "}"
            table = tables.get(name.lower())
            edge = _edge(platform, file, line + offset, operation, table or name, verb, read, bool(table))
            if provenance and name in provenance[1]:
                edge["effect"] += f" (possible target of {provenance[0]} from Kotlin queue bindings)"
            yield edge
    for site, action, args in inserts:
        matches = {table for token in re.findall(r'\w+', args) for table in entities.get(token, ())}
        table = next(iter(matches)) if len(matches) == 1 else None
        yield _edge(platform, *site, table or "Room entity", "@" + action, False, bool(table))
    yield from _swift_defaults(defaults, keys, groups, builders, prefixes)


def _swift_storage_closures(path, rows):
    """Follow a private callback initialized to a direct storage adapter by default."""
    fields, implementations, shadowed = set(), defaultdict(set), set()
    defaults = {}
    for kind, text, line, owner, method in _sites(path, rows):
        if kind == "property_declaration" and (field := re.match(r'private let (\w+): \([^)]*\) ->', text)):
            fields.add((owner, field[1]))
        elif kind == "init_declaration":
            for match in re.finditer(
                    r'(\w+): @escaping \([^)]*\) -> \w+ = \{ (\w+\.\w+)\(([^{}]*)\) \}', text):
                assigned = re.search(r'(?m)^\s*self\.(\w+) = ' + match[1] + r'\s*$', text)
                if assigned:
                    slot = re.search(r'\bfor: \$(\d+)\s*$', match[3])
                    implementations[owner, assigned[1]].add((
                        match[2], line + text.count("\n", 0, match.start()), int(slot[1]) if slot else None))
        elif kind == "function_declaration":
            # A function's default method reference binds the formal parameter
            # only for this overload. A local declaration can shadow it.
            head, _, body = text.partition("{")
            for ref in re.finditer(r'\b(\w+):\s*\(String\) -> \w+\?? = (\w+\.\w+)\(for:\)', head):
                if not re.search(r'\b(?:let|var|func)\s+' + ref[1] + r'\b|\b' + ref[1] + r'\s+in\b', body):
                    defaults[owner, method, ref[1]] = (ref[2], line + text.count("\n", 0, ref.start()), 0,
                                                       line, line + text.count("\n"))
            for name in re.findall(r'\b(?:let|var|func)\s+(\w+)|\b(\w+):\s*[^,()]+', text):
                shadowed.add((owner, method, name[0] or name[1]))
    return {key: next(iter(implementations[key])) for key in fields if len(implementations[key]) == 1}, shadowed, defaults


def _swift_account_lookup(root, nodes, path, owner, method, line, field, targets):
    """Trace a Keychain account built from a saved destination, falling back to a UUID."""
    if not (match := re.fullmatch(r'(\w+)\.(\w+)', field)):
        return
    name, key = match.groups()
    bindings = [(text, n) for kind, text, n, cls, fn in _sites(path, nodes[path])
                if cls == owner and fn == method and kind == "property_declaration" and n < line
                and re.match(r'(?:let|var)\s+' + name + r'\b', text)]
    if len(bindings) != 1:
        return
    (text, start), = bindings
    binding = re.match(r'let ' + name + r'\s*=\s*(\w+)\(\s*' + key +
                       r':\s*(\w+)\.(\w+)\([\w.,:\s]*\)\s*\?\?\s*UUID\(\)\.uuidString\s*,', text)
    if not binding:
        return
    model, store, lookup = binding.groups()
    module = path.relative_to(root).parts[1]
    prefix = f"iOS/{module}/"
    methods = defaultdict(list)
    for source, rows in nodes.items():
        if source.relative_to(root).parts[1] != module:
            continue
        for kind, value, n, cls, fn in _sites(source, rows):
            if (kind == "function_declaration" and cls == store) or (kind == "init_declaration" and cls == model):
                methods[cls, fn].append((source, value, n))
    if len(methods[model, "init"]) != 1 or len(methods[store, lookup]) != 1:
        return
    init = methods[model, "init"][0][1]
    if not re.search(r'(?m)^\s*self\.' + key + r'\s*=\s*' + key + r'\s*$', init):
        return
    source, body, n = methods[store, lookup][0]
    select = re.search(r'\{\s*(?:return\s+)?(\w+)\([\w.,:\s]*\)\.first\s*\{[^{}]*\}\?\.' + key + r'\s*\}$', body)
    if not select or len(methods[store, select[1]]) != 1:
        return
    reader = store + "." + select[1]
    reader_file, _, _ = methods[store, select[1]][0]
    if not any(kind == "call_expression" and cls == store and fn == select[1]
               and (call := re.match(r'(\w+)\(', value))
               and "read" in targets.get(store + "." + call[1], {}).get(prefix + store + "." + call[1], ())
               for kind, value, _, cls, fn in _sites(reader_file, nodes[reader_file])):
        return
    symbol = store + "." + lookup
    for file, number, src, dest in (
            (source, n + body.count("\n", 0, select.start(1)), reader, symbol),
            (path, start + text.count("\n", 0, binding.start(2)), symbol, owner + "." + method)):
        yield {"section": "iOS", "file": file.relative_to(root).as_posix(), "line": number, "kind": "call",
               "from": prefix + src, "to": prefix + dest, "when": "read via " + src,
               "effect": f"Uses {model}.{key} via {symbol} or UUID().uuidString for the Keychain account"}


def _swift_request_bindings(root, paths, nodes, targets, local, edges):
    """Trace request-scoped waits through local URL forwarding, without exposing endpoints."""
    # Only extend adapters whose generated key actually hashes a request component.
    waiters = {row["from"] for row in edges if row.get("runtime") and row["when"] == "set"
               and ".lastPathComponent" in row["to"]}
    if not waiters:
        return {}
    extra = [p for p in paths if p not in nodes and re.search(r'\bpath\(\[|\bpath:\s*\w+\.\w+\(', p.read_text())]
    kinds = ["class_declaration", "function_declaration", "call_expression", "property_declaration"]
    routes, helpers = defaultdict(set), defaultdict(set)
    for path, rows in (nodes | ast_nodes(root, extra, "Swift", kinds)).items():
        for kind, text, line, owner, method in _sites(path, rows):
            if kind == "call_expression" and (via := re.match(r'url\(server: \w+, path: (\w+\.\w+)\(', text)):
                helpers[owner + "." + method].add(via[1])
            if kind != "function_declaration":
                continue
            # Read the generated path's final literal. Ignore dynamic segments and comments.
            tail = re.search(r'\{\s*path\(\[\s*(?:[\w"]+,\s*)*"([\w.-]+)",?\s*\]\)\s*\}\s*$', text)
            if tail:
                routes[owner + "." + method].add((tail[1], f"{path.relative_to(root)}:{line}"))

    evidence = {}
    for waiter in waiters:
        cls, name = waiter.rsplit("/", 1)[-1].rsplit(".", 1)
        path = root / next(e["file"] for e in edges if e["from"] == waiter and e.get("runtime"))
        calls, declarations = {}, {}
        for kind, text, line, owner, method in _sites(path, nodes[path]):
            if owner != cls:
                continue
            if kind == "function_declaration":
                declarations[method] = text, line
            if kind == "call_expression" and (call := re.match(r'!?(\w+)\(([\w.]+)[,)]', text)):
                calls[method, line, call[1]] = call[2]
        prefix = waiter.rsplit(".", 1)[0]
        # Local nested readers contribute their own directions to the outer function.
        for caller, _, callee in calls:
            if caller != name or (path, cls + "." + callee) not in local:
                continue
            if not re.search(r'\bfunc ' + re.escape(callee) + r'\(', declarations[name][0]):
                continue
            for directions in targets[cls + "." + callee].values():
                targets[cls + "." + name][waiter].update(directions)
        for (caller, _, callee), arg in calls.items():
            if callee != name or caller not in declarations:
                continue
            fn = declarations[caller][0]
            if not (param := re.search(r'\bfunc \w+\(\s*_ (\w+): (URLRequest|URL)\b', fn)):
                continue
            if param[2] == "URLRequest":
                if not re.search(r'\blet ' + re.escape(arg) + r' = ' + param[1] + r'\.url\b', fn):
                    continue
            elif arg != param[1]:
                continue
            symbol = cls + "." + caller
            targets[symbol][prefix + "." + caller].update(targets[cls + "." + name][waiter])
            local.add((path, symbol))
            for (source, line, dest), value in calls.items():
                if dest != caller or source not in declarations:
                    continue
                body, start = declarations[source]
                before = "\n".join(body.splitlines()[:line - start])
                if param[2] == "URLRequest":
                    request = re.search(r'\b(?:let|var) ' + value + r' = URLRequest\(url: (\w+)[,)]', before)
                    if not request or re.search(r'\b' + value + r'(?:\.url)?\s*=(?!=)', before[request.end():]):
                        continue
                    value = request[1]
                url = re.search(r'\blet ' + re.escape(value) + r' = (?:URL\(string: \w+\.baseURL \+ )?(\w+\.\w+)\(', before)
                if url:
                    route, = helpers[url[1]] if len(helpers[url[1]]) == 1 else (url[1],)
                    if len(routes[route]) == 1:
                        segment, location = next(iter(routes[route]))
                        evidence[path, line, symbol] = f"request scope {route} (last segment {segment} at {location})"
    return evidence


def _kotlin_store_functions(root, nodes, edges):
    """Export file-level key adapters by package, never by an unqualified name alone."""
    adapters = defaultdict(set)
    for edge in edges:
        if edge.get("runtime"):
            op = edge["to" if edge["kind"] == "read" else "from"]
            adapters[root / edge["file"]].add(op.rsplit("/", 1)[-1])
    exports = defaultdict(set)
    for path, symbols in adapters.items():
        package = next((n["text"].split()[-1] for n in nodes[path] if n["ruleId"] == "package_header"), None)
        if not package:
            continue
        module = path.relative_to(root).parts[1]
        for row in nodes[path]:
            if row["ruleId"] != "function_declaration" or row["range"]["start"]["column"] != 0:
                continue
            match = re.match(r'(?:(?:internal|public) )?fun (\w+)\(', row["text"])
            if match and path.stem + "." + match[1] in symbols:
                exports[module, package + "." + match[1]].add(path.stem + "." + match[1])
    return {key: next(iter(values)) for key, values in exports.items() if len(values) == 1}


def _kotlin_imports(module, rows, exports):
    package = next((n["text"].split()[-1] for n in rows if n["ruleId"] == "package_header"), "")
    names = {key.split(".")[-1]: value for (m, key), value in exports.items()
             if m == module and key.rsplit(".", 1)[0] == package}
    shadowed = set()
    for row in rows:
        if row["ruleId"] == "import_header" and (im := re.fullmatch(r'import ([\w.]+)(?: as (\w+))?', row["text"])):
            label = im[2] or im[1].split(".")[-1]
            if (module, im[1]) in exports:
                names[label] = exports[module, im[1]]
            else:
                shadowed.add(label)
        if (row["ruleId"] in ("function_declaration", "property_declaration")
                and (declaration := re.search(r'\b(?:fun|val|var) (\w+)', row["text"]))):
            shadowed.add(declaration[1])
    return {k: v for k, v in names.items() if k not in shadowed}


def _callers(root, paths, platform, edges, nodes, enums, receivers):
    """Follow unambiguous type-qualified adapter calls, including Swift method references."""
    targets: defaultdict[str, defaultdict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    families: defaultdict[str, list[tuple[dict, str, str, str]]] = defaultdict(list)
    local = set()
    for edge in edges:
        kind = edge["kind"]
        if kind == "unresolved" and platform == "iOS":
            key = "from" if edge["from"].startswith("Unresolved: ") else "to"
            if (member := re.search(r"\{(\w+)\.rawValue\}", edge[key])) and member[1] in enums:
                kind = "read" if key == "from" else "write"
                adapter = edge["to" if key == "from" else "from"]
                families[adapter].append((edge, key, member[1], member[0]))
        if kind not in ("read", "write"):
            continue
        operation = edge["to" if kind == "read" else "from"]
        if "/" in operation and edge["when"] != "getSharedPreferences":
            symbol = operation.rsplit("/", 1)[1]
            if re.fullmatch(r"[A-Z]\w*\.\w+", symbol):
                targets[symbol][operation].add(kind)
                local.add((root / edge["file"], symbol))
    if not targets:
        return
    keychain = {row["to" if row["kind"] == "read" else "from"] for row in edges
                if row.get("runtime") and row["when"].startswith("SecItem")}
    requests = _swift_request_bindings(root, paths, nodes, targets, local, edges) if platform == "iOS" else {}
    names = re.compile(r"\b(?:" + "|".join(sorted({k.split(".")[0] for k in targets})) + r")\s*\.")
    exports = _kotlin_store_functions(root, nodes, edges) if platform == "Android" else {}
    imported = re.compile(r"\b(?:" + "|".join(sorted({key.rsplit(".", 1)[1] for _, key in exports})) + r")\b") if exports else None
    files = []
    for path in paths:
        if path not in nodes:
            source = path.read_text()
            if names.search(source) or (imported and imported.search(source)):
                files.append(path)
    kinds = ["function_declaration", "class_declaration", "property_declaration", "call_expression"]
    kinds += ["for_statement"] + (["init_declaration", "ternary_expression"] if platform == "iOS" else ["object_declaration", "import_header", "package_header"])
    nodes.update(ast_nodes(root, files, "Swift" if platform == "iOS" else "Kotlin", kinds))
    for path, rows in nodes.items():
        relative = path.relative_to(root)
        prefix = f"{platform}/{relative.parts[1]}/"
        imported_names = _kotlin_imports(relative.parts[1], rows, exports) if exports else {}
        callbacks, shadowed, defaults = _swift_storage_closures(path, rows) if platform == "iOS" else ({}, set(), {})
        for kind, text, line, owner, method in _sites(path, rows):
            if kind != "call_expression" or not method:
                continue
            call = re.match(r"^!?(?:(\w+)\s*\??\.\s*)?(\w+)\s*\(", text)
            if not call:
                continue
            receiver = receivers.get((path, owner, method, call[1]), call[1])
            symbol = (receiver or owner) + "." + call[2]
            callback = callbacks.get((owner, call[2])) if not call[1] else None
            default = defaults.get((owner, method, call[2])) if not call[1] else None
            if default and default[3] <= line <= default[4]:
                callback = default[:3]
                symbol = default[0]
            elif callback and (owner, method, call[2]) not in shadowed:
                symbol = callback[0]
            elif not call[1] and (path, symbol) not in local:
                if call[2] not in imported_names:
                    continue
                symbol = imported_names[call[2]]
            if len(targets.get(symbol, {})) != 1:
                continue
            (adapter, directions), = targets[symbol].items()
            caller = prefix + owner + "." + method
            if caller == adapter:
                continue
            action = "References" if re.fullmatch(r"\s*(?:\w+:\s*)+\)", text[call.end():]) else "Calls"
            if callback and symbol == callback[0]:
                action = f"Uses {call[2]} with default at {relative.as_posix()}:{callback[1]}"
                if adapter in keychain and callback[2] is not None and (args := re.fullmatch(r'([\w., ]+)\)', text[call.end():])):
                    parts = args[1].split(",")
                    if len(parts) > callback[2]:
                        field = parts[callback[2]].strip()
                        action += f" with account selector {field}"
                        if links := list(_swift_account_lookup(root, nodes, path, owner, method, line, field, targets)):
                            yield from links
                            action += " via " + links[-1]["from"].rsplit("/", 1)[-1]
                action += " calling"
            # A literal Swift case narrows an otherwise open first parameter at this call only.
            for edge, key, enum, token in families.get(adapter, ()):
                member_arg = re.match(r"\s*(?:" + enum + r")?\.(\w+)\s*[,)]", text[call.end():])
                if not member_arg or member_arg[1] not in enums[enum][1]:
                    continue
                signature = re.compile(r"\bfunc\s+" + call[2] + r"\s*\(\s*_\s+\w+:\s*" + enum + r"\s*[,)]")
                if not any(kind == "function_declaration" and scope + "." + name == symbol and signature.search(fn)
                           for kind, fn, _, scope, name in _sites(root / edge["file"], nodes[root / edge["file"]])):
                    continue
                value, location = enums[enum][1][member_arg[1]]
                store = edge[key].removeprefix("Unresolved: " + platform + ".").replace(token, value)
                if "{" in store:
                    continue
                access = _edge(platform, relative.as_posix(), line, caller, store,
                               edge["when"] + " via " + symbol, key == "from")
                access["effect"] += f" ({symbol} at {edge['file']}:{edge['line']}, {enum}.{member_arg[1]} at {location})"
                yield access
            detail = f"{action} {symbol} in {owner}.{method}"
            if adapter in keychain and (direct := re.fullmatch(r'for:\s*([\w.]+)\)', text[call.end():])):
                detail += f" with account selector {direct[1]}"
            if info := requests.get((path, line, symbol)):
                detail += " via " + info
            for direction in sorted(directions):
                source, dest = (adapter, caller) if direction == "read" else (caller, adapter)
                yield {"section": platform, "file": relative.as_posix(), "line": line, "kind": "call",
                       "from": source, "to": dest, "when": direction + " via " + symbol,
                       "effect": detail}


def scan(root: Path) -> list[dict]:
    root = root.resolve()
    ios = root / "chronicle-ios"
    swift = [p for module in ("chronicle", "ChronicleScreenTimeMonitor") for p in (ios / module).rglob("*.swift")]
    android = root / "chronicle"
    kotlin = [p for p in android.glob("*/src/*/**/*.kt")
              if not p.relative_to(android).parts[2].startswith(("test", "androidTest"))]
    rows = []
    for platform, paths in (("iOS", swift), ("Android", kotlin)):
        # Reuse declarations and calls only within this scan of this working tree.
        nodes: dict[Path, list[dict]] = {}
        flags: dict[tuple[str, str], dict[str, bool]] = {}
        enums = _key_types(root, platform, nodes, flags) if platform == "Android" else {}
        scanned = list(_module(root, platform, paths, nodes, enums, flags))
        if platform == "iOS":
            enums = _key_types(root, platform, nodes)
        direct = list(_enum_keys(root, platform, nodes, scanned, enums))
        files = {root / e["file"] for e in direct if e["kind"] == "unresolved" and
                 re.search(r'\{\w+\.(?:id|rawValue)\}', e["from"] + e["to"])}
        bindings, selectors, wrappers = _kotlin_receivers(root, paths, nodes, files, enums, flags) if platform == "Android" else ({}, {}, {})
        rows.extend(_callers(root, paths, platform, direct, nodes, enums, bindings))
        closed = _closed_inputs(root, nodes, enums, files, bindings, selectors, wrappers)
        if platform == "Android" and enums:
            for selector, values in _android_collections(root, nodes, enums, files):
                closed.setdefault(selector, values)
        if platform == "iOS" and enums:
            closed.update(_swift_default_collections(root, nodes, enums))
        routes = _android_routes(root, paths, nodes, enums) if platform == "Android" and enums else {}
        resolved = list(_enum_keys(root, platform, nodes, scanned, enums, closed, routes)) if closed or routes else direct
        # A known store can have a bounded set of keys or a genuinely open identity.
        # Reflect the final key classification on its store-level edge too.
        open_sites = {(e["file"], e["line"], e["when"]) for e in resolved if e["kind"] == "unresolved"}
        for edge in resolved:
            if (" (unresolved dynamic key)" in edge["effect"] and
                    (edge["file"], edge["line"], edge["when"]) not in open_sites):
                edge["effect"] = edge["effect"].replace(" (unresolved dynamic key)", " (key selected at runtime from possible values)")
        rows.extend(resolved)
    sites = {tuple(row.values()): row for row in rows}
    return sorted(sites.values(), key=lambda e: (e["file"], e["line"], e["from"], e["to"], e["when"]))
