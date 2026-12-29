"""Current source dependencies of Chronicle's PostgreSQL stores."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path


def _ast_scan(root: Path, language: str, kinds: list[str], args: list[str], text: str | None = None):
    rules = "---\n".join(f"id: {kind}\nlanguage: {language}\nrule:\n  kind: {kind}\n" for kind in kinds)
    result = subprocess.run(
        [os.environ.get("CHRONICLE_AST_GREP") or "ast-grep", "scan", "--inline-rules", rules,
         "--json=stream", *args], input=text, capture_output=True, text=True, cwd=root, check=False,
    )
    if result.returncode or result.stderr:
        raise ValueError(f"{language} ast-grep failed ({result.returncode}): {result.stderr.strip()}")
    return (json.loads(line) for line in result.stdout.split('\n') if line)


def _outer_first(node):
    offsets = node["range"]["byteOffset"]
    return offsets["start"], -offsets["end"]


def ast_nodes_text(root: Path, text: str, language: str, kinds: list[str]) -> list[dict]:
    """Parse a single in-memory source with the same rules and ordering as the file scan."""
    return sorted(_ast_scan(root, language, kinds, ["--stdin"], text), key=_outer_first)


def ast_nodes(root: Path, paths: list[Path], language: str, kinds: list[str]) -> dict[Path, list[dict]]:
    """Read declarations and expressions with the repo's ast-grep, outer scopes first."""
    grouped: dict[str, list[dict]] = defaultdict(list)
    for start in range(0, len(paths), 256):
        batch = [str(path.relative_to(root)) for path in paths[start:start + 256]]
        for row in _ast_scan(root, language, kinds, ["--no-ignore", "vcs", *batch]):
            grouped[row["file"]].append(row)
    for nodes in grouped.values():
        nodes.sort(key=_outer_first)
    return {root / file: rows for file, rows in grouped.items()}


# Relation links come only from SQL syntax. A comment or an occurrence of a table
# name in a Kotlin string is not itself a read.
_NAME = r'(?:"\w+"|\w+)(?:\.(?:"\w+"|\w+))?'
_DDL = re.compile(
    rf'\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:UNLOGGED\s+|MATERIALIZED\s+)?'
    rf'(TABLE|VIEW|FUNCTION|PROCEDURE)\s+(?:IF\s+NOT\s+EXISTS\s+)?({_NAME})', re.IGNORECASE)
_REFERENCE = re.compile(
    r'\b(INSERT\s+INTO|DELETE\s+FROM|UPDATE|TRUNCATE(?:\s+TABLE)?|FROM|JOIN)\s+(?:ONLY\s+)?'
    r'((?:\$\{[^{}\n]+\}|\$\w+|"[\w]+"|[\w.])+)', re.IGNORECASE)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'", re.DOTALL)
_SQL_HEAD = re.compile(r'\b(SELECT|UPDATE|INSERT|DELETE|TRUNCATE|FROM|JOIN)\b', re.IGNORECASE)
_TABLE = re.compile(r'\bval\s+(\w+)[^=]*=\s*PostgresTableDefinition\(\s*"([\w.]+)"')
_CONST = re.compile(r'\bval\s+(\w+)[^=]*=\s*("[\w.]+"|[\w.]+\.name)\s*$')
_PLACEHOLDER = re.compile(r'\$\{([\w.]+)\}|\$(\w+)')
_IMPORT = re.compile(r'^import (?:\w+\.)+?(\w+)\.(?:Companion\.)?(\w+)(?: as (\w+))?\s*$', re.MULTILINE)
_CALL = re.compile(r'(?<![.\w])(?:(\w+)\.)?(\w+)\s*\(([^(){}]*)')
_NESTED_CALL = re.compile('(?=' + _CALL.pattern + ')')
_FUN = re.compile(r'\bfun\s+(?:<[^>]*>\s*)?(?:(?:\w+\.)*(\w+)\.)?(\w+)\s*\(')
_KOTLIN_COMMENT = re.compile(r'//[^\n]*|/\*.*?\*/|""".*?"""|"(?:\\.|[^"\\])*"', re.DOTALL)
_CHOICE = re.compile(r'if\s*\((.+?)\)\s+("[\w.]+"|[\w.]+(?:\(\w+\))?)\s+else\s+("[\w.]+"|[\w.]+)')
_SQL_CALL = re.compile(r'\$\{(\w+)\(([^(){}]*)\)\}')
_FRAGMENT = re.compile(r'(?:^|\bWITH|,)\s*(\w+)(?:\s*\([\w,\s]*\))?\s+AS\s+(?:MATERIALIZED\s+)?\(', re.IGNORECASE)


def _blank(match: re.Match) -> str:
    return '\n' * match[0].count('\n') or ' '


def _keep_argument(match: re.Match) -> str:
    return match[0] if re.fullmatch(r'"[\w.]+"', match[0]) else _blank(match)


def _relation(name: str) -> str:
    return name.replace('"', '').lower().removeprefix('public.')


def _references(sql: str):
    ctes = {m.lower() for m in re.findall(
        r'(?:\bWITH(?:\s+RECURSIVE)?|,)\s*(\w+)\s*(?:\([\w,\s]*\))?\s+AS\b\s*(?:(?:NOT\s+)?MATERIALIZED\s+)?\(',
        sql, re.IGNORECASE)}
    for site in _REFERENCE.finditer(sql):
        verb = ' '.join(site[1].upper().split())
        table = site[2]
        read = verb in ('FROM', 'JOIN')
        tail = sql[site.end():].lstrip()
        if read and (tail.startswith('(') or table.lower() in ctes or table.upper() in ('LATERAL', 'UNNEST')):
            continue
        if read and re.search(r'\b(?:DISTINCT|EXTRACT\s*\(\w+|SUBSTRING\s*\([^()]*|REVOKE)\s*$',
                              sql[:site.start()], re.IGNORECASE):
            continue
        if verb == 'UPDATE' and (table.upper() == 'SET' or not re.match(r'(?:(?:AS\s+)?\w+\s+)?SET\b', tail, re.IGNORECASE)):
            continue
        yield verb, table, read, sql.count('\n', 0, site.start())


def _local_function_boundary(root, path, rows, kinds):
    """Disambiguate a local function followed by a parenthesized statement, preserving byte offsets."""
    for row in rows:
        if row['ruleId'] != 'ERROR' or not row['text'].endswith('}') or not _FUN.search(row['text']):
            continue
        original = path.read_bytes()
        end = row['range']['byteOffset']['end']
        if match := re.match(rb'\r?\n[ \t]+(?=\()', original[end:]):
            pos = end + match.end() - 1
            parsed = ast_nodes_text(root, (original[:pos] + b';' + original[pos + 1:]).decode(), 'Kotlin', kinds)
            if (any(n['ruleId'] == 'function_declaration' and n['range']['byteOffset']['end'] == end for n in parsed)
                    and all(n['ruleId'] != 'ERROR' for n in parsed)):
                return parsed
    return rows


def _kotlin(root: Path, source: Path, tables: set[str], schema):
    """Find SQL literals and index the operations using their containing properties."""
    files = sorted(source.rglob('*.kt'))
    imports = {}
    constructors: Counter[str] = Counter()
    call_sources = []
    for path in files:
        text = path.read_text()
        imports[path] = {alias or key: (owner, key) for owner, key, alias in _IMPORT.findall(text)}
        call_sources.append(_KOTLIN_COMMENT.sub(_blank, text))
        if 'SourceTable' in text or 'CollectionExportDefinition' in text:
            code = call_sources[-1]
            # Every use must be explained before treating an internal constructor as finite.
            constructors.update(re.findall(r'\b(\w+SourceTable|CollectionExportDefinition)\s*\(', code))
            constructors.update(re.findall(r'::\s*(\w+SourceTable|CollectionExportDefinition)\b', code))
            constructors.update(key for _, key, alias in _IMPORT.findall(code)
                                if alias and (key.endswith('SourceTable') or key == 'CollectionExportDefinition'))
    kinds = [
        'class_declaration', 'object_declaration', 'property_declaration', 'function_declaration',
        'class_parameter', 'string_literal', 'ERROR',
    ]
    nodes = ast_nodes(root, files, 'Kotlin', kinds)
    if not nodes:
        raise ValueError(f"No Kotlin source declarations discovered under {source}")
    constants: dict[str, set[str]] = defaultdict(set)
    calls = defaultdict(list)
    readers = defaultdict(set)
    aliases = defaultdict(set)
    parameters = {}
    selectors: dict[tuple, object] = {}
    for code in call_sources:
        for reference in re.findall(r'::\s*(\w+)', code):
            selectors['methodRef', '', reference] = True
    for name, count in constructors.items():
        selectors['constructors', '', name] = count
    fragments: dict[tuple, set[str]] = defaultdict(set)
    helpers = {}
    literals = []
    errors = []
    scopes = {}
    for path, rows in nodes.items():
        rows = _local_function_boundary(root, path, rows, kinds)
        file = path.relative_to(root).as_posix()
        references = None
        file_scope = set()
        declared: dict[str, dict[str, str]] = defaultdict(dict)
        stack: list[tuple[int, str, str, str]] = []
        for row in rows:
            offsets = row['range']['byteOffset']
            while stack and stack[-1][0] <= offsets['start']:
                stack.pop()
            owner, method, prop = stack[-1][1:] if stack else (path.stem, '', '')
            kind, text = row['ruleId'], row['text']
            line = row['range']['start']['line'] + 1
            if kind in ('class_declaration', 'object_declaration'):
                if declaration := re.search(r'\b(?:class|interface|object)\s+(\w+)', text):
                    owner, method = declaration[1], ''
                    if re.search(rf'\binternal class {owner}\s*\(', text[:declaration.end() + 1]):
                        selectors['internal', '', owner] = True
            elif kind == 'class_parameter':
                if member := re.search(r'\bval\s+(\w+):\s*(\w+)', text):
                    declared[owner][member[1]] = member[2]
                    if member[2].endswith('SourceTable'):
                        selectors['type', owner, member[1]] = member[2]
                if parameter := re.match(r'(?:\w+\s+)*val\s+(\w+):\s*\(.*\)\s*->.*=\s*\{', text):
                    method = parameter[1]
                    scopes[owner, method] = text
            elif kind == 'function_declaration' and (signature := _FUN.search(text)):
                owner, method = signature[1] or owner, signature[2]
                body = text[signature.end():]
                caller = (owner, method)
                scopes[caller] = text
                selectors['location', owner, method] = (file, line)
                if 'assetsFor(' in text and 'filterNot' in body and 'StorageLayout.isModern' in body:
                    selectors['layout', owner, method] = body
                if 'private' in text[:signature.start()].split():
                    if references is None:
                        code = _KOTLIN_COMMENT.sub(lambda m: m[0] if m[0].startswith('"') else ' ', path.read_text())
                        references = Counter(re.findall(r'\b\w+\b', code))
                    # A method reference, overload or unparsed call keeps the template open.
                    selectors['references', owner, method] = references[method] - 1
                if 'when (it.id)' in body:
                    for asset, table in re.findall(r'"([\w-]+)"\s*->\s*it\.copy\(tableName\s*=\s*"([\w.]+)"', body):
                        selectors['asset', owner, asset] = table
                parameters[caller] = dict(re.findall(r'\b(\w+)\s*:\s*(\w+)', body.split(')', 1)[0]))
                # An argument shadows both class fields and imported constants.
                for name in parameters[caller]:
                    constants.setdefault(f'{owner}.{method}.{name}', set())
                if (selectors.get(('internal', '', owner)) and 'private' not in text[:signature.start()].split()
                        and re.search(r'\btable:\s*String,\s*rows:\s*List<\w+>', body.split(')', 1)[0])):
                    # Include untyped calls and method references as a cross-check, not as bindings.
                    # Ignore unrelated zero/one-argument callbacks and method declarations.
                    possible = re.compile(rf'::\s*{method}\b|\b{method}\s*\([^(){{}}]*?,[^(){{}}]*?,')
                    selectors['module', owner, method] = sum(
                        len(possible.findall(_FUN.sub('(', code))) for code in call_sources if owner in code)
                # A special table can be handed to a different query instead of the generic SQL below it.
                for guard in re.finditer(r'if\s*\(\s*(\w+)\s*==\s*"(\w+)"\s*\)\s*\{\s*(\w+)\([\w, ]*\)'
                                         r'\s*\}\s*else\s*\{[^{}"]*?\bquery\(\s*(?=""")', body):
                    query_line = line + text.count('\n', 0, signature.end() + guard.end())
                    selectors['guard', file, query_line] = guard.groups()
                if dispatch := re.match(r'(\w+):\s*PostgresTableDefinition\):\s*String\s*=\s*when\s*\(\1.name\)', body):
                    for case in re.finditer(r'^\s*([\w., ]+)\s+->\s*(""".*?"""|"[^"]+")', body, re.MULTILINE | re.DOTALL):
                        for symbol in case[1].split(','):
                            selectors['projection', method, symbol.strip().removesuffix('.name')] = (
                                dispatch[1], case[2].strip('"'))
                if defined := re.search(r'^\s*[^)]*\)\s*:\s*PostgresTableDefinition\s*=\s*'
                                        r'PostgresTableDefinition\("([\w.]+)"', body):
                    helpers[caller] = defined[1]
                if ((conditional := re.match(r'[^)]*\)\s*(?::\s*String\s*)?=\s*', body))
                        and (choice := _CHOICE.match(body, conditional.end()))):
                    helpers[caller] = choice
                for destructured in re.finditer(r'val\s+\(\w+,\s*(\w+)\)\s*=\s*when\s*\([^)]+\)\s*\{([^}]+)\}', body):
                    options = re.findall(r'\s+to\s+([\w.]+\.name)', destructured[2])
                    if options:
                        selectors[owner, method, destructured[1]] = options
                for loop in re.finditer(r'listOf\(([^()]*)\)\.forEach\s*\{\s*(\w+)\s*->', body):
                    if re.fullmatch(r'(?:\s*"\w+"\s*,?)+\s*', loop[1]):
                        selectors[owner, method, loop[2]] = re.findall(r'"\w+"', loop[1])
                clean = _KOTLIN_COMMENT.sub(_blank, body)
                types = declared[owner] | parameters[caller] | dict(re.findall(r'\bval\s+(\w+)\s*=\s*([A-Z]\w*)\s*\(', clean))
                lookups = dict(re.findall(r'\bval\s+(\w+)\s*=\s*(\w+)\[', clean))
                for variable, registry in lookups.items():
                    if entry := re.search(r':\s*Map<\w+,\s*(\w+)>', scopes.get((owner, registry), '')):
                        types[variable] = entry[1]
                for token in set(re.findall(r'(?<!\.)\b\w+\b', clean)):
                    readers[imports[path].get(token, (owner, token))].add(f'{owner}.{method}')
                    if token in file_scope:
                        readers[path.stem, token].add(f'{owner}.{method}')
                for receiver, key in re.findall(r'\b(\w+)\.(\w+)', clean):
                    readers[types.get(receiver, receiver), key].add(f'{owner}.{method}')
                for map_name, token in re.findall(r'(\w+)\.keys\.joinToString\([^)]*\)\s*\{\s*(\w+)\s*->', body):
                    if isinstance(values := selectors.get((owner, 'mapKeys', map_name)), list):
                        selectors[owner, method, token] = [value or '$' + token for value in values]
                        selectors[owner, 'keys:' + method, token] = values
                code = _KOTLIN_COMMENT.sub(_keep_argument, body)
                first = line + text.count('\n', 0, signature.end())
                for call in _NESTED_CALL.finditer(code):
                    receiver = owner if call[1] in (None, 'this') else types.get(call[1])
                    if receiver:
                        call_line = first + code.count('\n', 0, call.start())
                        arguments = call[3].split(',')
                        if arguments[-1].rpartition('=')[-1].strip() == 'PostgresTableDefinition':
                            literal = re.match(r'\(\s*"[\w.]+"\s*\)', code[call.end(3):])
                            if literal:
                                arguments[-1] += literal[0]
                        calls[receiver, call[2]].append((caller, file, call_line, arguments))
                        if call[1] in lookups:
                            selectors['mapCall', file, call_line] = lookups[call[1]]
            elif kind == 'property_declaration':
                if key_map := re.search(r'\bval\s+(\w+)[^=]*=[\s\S]*?mapOf\(', text):
                    keys = re.findall(r'("[\w.]+")\s+to\s+', text)
                    if keys:
                        # Only simple map literals with a constant key for every entry are exhaustive.
                        closed = re.fullmatch(r'(?:\s*"[\w.]+"\s+to\s+(?:\w+|"[^"]*"(?:\s*\+\s*"[^"]*")*)\s*,)+'
                                             r'\s*\)\s*\}?\s*', text[key_map.end():])
                        selectors[owner, 'mapKeys', key_map[1]] = keys if closed else [*keys, None]
                for assoc in re.finditer(
                        r'listOf\(([^()]+)\)\.associate\s*\{\s*\(\w+,\s*(\w+)\)\s*->\s*\w+\s+to\s+(\w+)\(\w+,\s*\2\)', text):
                    selectors[owner, assoc[3], assoc[2]] = re.findall(r'\bto\s+("\w+")', assoc[1])
                if local := re.search(r'\bval\s+(\w+)(?:\s*:\s*\w+)?\s*=\s*', text):
                    key = (owner, method or prop, local[1])
                    expression = text[local.end():]
                    if choice := _CHOICE.fullmatch(expression):
                        selectors[key] = choice
                    elif called := _CALL.fullmatch(expression.rstrip(')')):
                        selectors[key] = (owner, called[2])
                    elif template := re.fullmatch(r'"([\w.]*\$\w+)"', expression):
                        selectors[key] = [template[1]]
                if binding := _TABLE.search(text):
                    tables.add(_relation(binding[2]))
                    # A local definition must not replace a namesake parameter of a different SQL template.
                    if method:
                        constants[f'{owner}.{method}.{binding[1]}'].add(binding[2])
                    else:
                        constants[owner + '.' + binding[1]].add(binding[2])
                        if binding[1].isupper():
                            constants[binding[1]].add(binding[2])
                elif binding := _CONST.search(text):
                    scope = owner + ('.' + (method or prop) if method or prop else '')
                    constants[scope + '.' + binding[1]].add(binding[2])
                    if not method and not prop and binding[1].isupper():
                        constants[binding[1]].add(binding[2])
                if not method and not prop and (decl := re.search(r'\bval\s+(\w+)', text)):
                    prop = decl[1]
                    scopes[owner, prop] = text
                    if not stack:
                        file_scope.add(prop)
            elif kind == 'ERROR':
                affected = f'{owner}.{method or prop}' if method or prop else owner
                end = row['range']['end']['line'] + 1
                errors.append(_edge(file, line, affected, 'unparsed Kotlin', 'Syntax', True, set(),
                                    reason=f'ast-grep reported an ERROR on lines {line}–{end}'))
                continue
            elif kind == 'string_literal':
                resource = 'selfhost/' + text.strip('"')
                if (resource.endswith('.sql') and resource in schema
                        and path.read_bytes()[:offsets['start']].endswith(b'restoreResource(')):
                    literals.append((resource, 1, owner, method, prop, schema[resource]))
                    fragments[owner, method or prop].update(
                        name.lower() for name in _FRAGMENT.findall(schema[resource]))
                if method or prop:
                    fragments[owner, method or prop].update(
                        alias.lower() for alias in _FRAGMENT.findall(text.strip('"')))
                if method:
                    for invocation in _SQL_CALL.finditer(text):
                        calls[owner, invocation[1]].append(((owner, method), file,
                            line + text.count('\n', 0, invocation.start()), invocation[2].split(',')))
                for match in _PLACEHOLDER.finditer(text):
                    key = match[1] or match[2]
                    source_key = imports[path].get(key, (owner, key))
                    if method:
                        readers[source_key].add(f'{owner}.{method}')
                    elif prop:
                        aliases[source_key].add((owner, prop))
                if _SQL_HEAD.search(text):
                    quote = 3 if text.startswith('"""') else 1
                    literals.append((file, line, owner, method, prop, text[quote:-quote].replace('\\"', '"')))
                continue
            stack.append((offsets['end'], owner, method, prop))
    for key in aliases:
        pending = list(aliases[key])
        seen = {key}
        while pending:
            alias = pending.pop()
            if alias not in seen:
                seen.add(alias)
                readers[key].update(readers[alias])
                pending.extend(aliases.get(alias, ()))
    for key, value in list(selectors.items()):
        if isinstance(value, tuple) and value in helpers:
            result = helpers[value]
            if isinstance(result, str):
                constants['.'.join(v for v in key if v)].add(result)
                if key[1] == '':
                    constants[key[2]].add(result)
                tables.add(result)
            else:
                selectors[key] = result
    # A CTE fragment can reference the common prefix or CTEs of its enclosing query.
    for key, dependents in aliases.items():
        if dependents:
            fragments[key].update(set.intersection(*(fragments[other] for other in dependents)))
    for (cls, method), body in scopes.items():
        for use in re.finditer(r'\.(\w+)\.all\s*\{\s*\((\w+),\s*\w+\)\s*->\s*(\w+)\((\w+),\s*\2\)', body):
            keys = [v for (_, scope, name), v in selectors.items() if scope == 'mapKeys' and name == use[1]]
            if len(keys) == 1:
                selectors[cls, 'keys:' + method, use[2]] = keys[0]
    _optional_projectors(root, calls, scopes, parameters, selectors)
    return readers, literals, constants, calls, parameters, errors, selectors, fragments, scopes


def _optional_projectors(root, calls, scopes, parameters, selectors):
    """A secondary upload table is reachable only when the projector passes optional rows."""
    for entry, body in scopes.items():
        if not selectors.get(('module', *entry)):
            continue
        body = _KOTLIN_COMMENT.sub(_keep_argument, body)
        for rows, table in re.findall(
                r'if \((\w+)\.isEmpty\(\)\) null else \w+\([^()]*?, "(\w+)", \1\)', body):
            if rows not in parameters[entry] or not re.search(rf'\b{rows}: List<\w+> = emptyList\(\)', body):
                continue
            slot = list(parameters[entry]).index(rows)
            sites = {(root / file, line): caller for caller, file, line, _ in calls[entry]}
            # The preceding argument may be a multi-line map lambda. Count only top-level arguments.
            paths = sorted({path for path, _ in sites})
            for path, nodes in ast_nodes(root, paths, 'Kotlin', ['call_expression', 'value_argument']).items():
                for i, node in enumerate(nodes):
                    line = node['range']['start']['line'] + 1
                    if node['ruleId'] != 'call_expression' or (path, line) not in sites:
                        continue
                    if not re.match(rf'(?:\w+\.)?{entry[1]}\s*\(', node['text']):
                        continue
                    bounds = node['range']['byteOffset']
                    start = bounds['start']
                    args = []
                    for child in nodes[i + 1:]:
                        offsets = child['range']['byteOffset']
                        if offsets['start'] >= bounds['end']:
                            break
                        if child['ruleId'] == 'value_argument' and offsets['start'] >= start:
                            args.append(child['text'])
                            start = offsets['end']
                    named = [arg.partition('=')[2].strip() for arg in args if re.match(rf'{rows}\s*=', arg)]
                    supplied = named[0] if named else (args[slot] if len(args) > slot else '')
                    if re.match(r'\w+\s*=', supplied):
                        continue
                    if supplied and supplied not in ('emptyList()', 'listOf()'):
                        links = selectors.setdefault(('secondary', '.'.join(entry), table), [])
                        links.append(('.'.join(sites[path, line]), path.relative_to(root).as_posix(), line, rows))


def _edge(file, line, operation, table, verb, read, tables, *, via="", section="PostgreSQL", reason="", runtime=""):
    name = (_relation(table) or table + '<dynamic>') if '$' not in table and not runtime else table
    metadata = name.startswith(('pg_', 'information_schema.')) and '$' not in name
    known = name in tables or metadata or bool(runtime)
    kind = ('read' if read else 'write') if known else 'unresolved'
    target = name if known else f'Unresolved: {name}'
    source, dest = (target, operation) if read else (operation, target)
    effect = ('Reads ' if read else 'Writes ') + target
    if via:
        effect += ' via ' + via
    if metadata:
        effect += ' (PostgreSQL metadata)'
    if not known:
        reason = reason or ('runtime relation' if '$' in table or '<dynamic>' in name else 'no matching declaration')
        effect += f' ({reason})'
    return {'section': section, 'from': source, 'to': dest, 'when': verb, 'effect': effect,
            'file': file, 'line': line, 'kind': kind, **({'runtime': runtime} if runtime else {})}


_TRIGGER = re.compile(
    rf'\bON\s+({_NAME})\s+REFERENCING\s+([^;]+?)\s+FOR\s+EACH\s+STATEMENT\s+EXECUTE\s+FUNCTION\s+({_NAME})\s*\(',
    re.IGNORECASE)
def _keep_sql_string(match: re.Match) -> str:
    return match[0] if match[0].startswith("'") else _blank(match)


def _quoted_names(text):
    return re.findall(r"'(\w+)'", text)


def _loop_targets(sources):
    """Resolve the declared array suppliers and FOREACH loops used by trigger/erasure SQL."""
    arrays = {}
    for sql in sources.values():
        for match in re.finditer(
                rf'CREATE FUNCTION\s+({_NAME})\(\)\s+RETURNS text\[\][^;]*?SELECT ARRAY\[([^]]+)\]', sql, re.IGNORECASE):
            arrays[match[1]] = _quoted_names(match[2])
    for file, sql in sources.items():
        for loop in re.finditer(r'FOREACH\s+(\w+)\s+IN ARRAY\s+(.*?)\s+LOOP\b(.*?)END LOOP', sql, re.IGNORECASE | re.DOTALL):
            names = set()
            for array in re.findall(r'ARRAY\[([^]]+)\]', loop[2], re.IGNORECASE):
                names.update(_quoted_names(array))
            for function in re.findall(r'([\w.]+)\(\)', loop[2]):
                names.update(arrays.get(function, ()))
            for skip in re.findall(rf'CONTINUE WHEN {loop[1]} IN \(([^)]+)\)', loop[3], re.IGNORECASE):
                names.difference_update(_quoted_names(skip))
            names.difference_update(re.findall(r"array_remove\([^,]+,\s*'(\w+)'\)", loop[2], re.IGNORECASE))
            for template in re.finditer(rf"format\('([^']+)'\s*,\s*{loop[1]}\b", loop[3], re.IGNORECASE):
                line = sql.count('\n', 0, loop.start(3) + template.start(1)) + 1
                for name in sorted(names):
                    yield file, line, template[1].replace('%I', name)


def _transitions(sql, triggers):
    for match in _TRIGGER.finditer(sql):
        function = _relation(match[3]) + '()'
        for alias in re.findall(r'TABLE\s+AS\s+(\w+)', match[2], re.IGNORECASE):
            triggers[function, alias.lower()].add(_relation(match[1]))


def _archive_views(file, sql, tables, edges):
    """Follow ALTER ... SET SCHEMA and the offline migration's VALUES-driven view definitions."""
    for move in re.finditer(r"ALTER TABLE (\w+)\.%I SET SCHEMA (\w+)'\s*,\s*(\w+)", sql, re.IGNORECASE):
        before = sql[:move.start()]
        loop = re.search(rf'FOREACH {move[3]} IN ARRAY (\w+) LOOP\s+EXECUTE format\(\'$', before, re.IGNORECASE)
        if not loop:
            continue
        for stage in re.finditer(r'FOR (\w+) IN SELECT \* FROM \(VALUES(.*?)\)\s+AS \w+\((\w+),', before, re.IGNORECASE | re.DOTALL):
            if f"array_append({loop[1]}, {stage[1]}.{stage[3]})" not in before[stage.end():]:
                continue
            for row in re.finditer(r"\('(\w+)',", stage[2]):
                old, new = f'{move[1]}.{row[1]}', f'{move[2]}.{row[1]}'
                tables.add(_relation(new))
                edges.append(_edge(file, sql.count('\n', 0, stage.start(2) + row.start()) + 1, new, old,
                                   'SET SCHEMA', True, tables, section='PostgreSQL schema'))

    definitions = re.finditer(
        rf'CREATE VIEW ({_NAME})\s*\((\w+),\s*(\w+),[^;]+?\bAS VALUES\b([^;]+);', sql, re.IGNORECASE)
    for values in definitions:
        loop = re.search(rf'FOR (\w+) IN SELECT \* FROM {re.escape(values[1])} LOOP\b(.*?)END LOOP;\s*EXECUTE',
                         sql, re.IGNORECASE | re.DOTALL)
        if not loop:
            continue
        rows = re.findall(r"\('(\w+)',\s*'(\w+)',", values[4])
        if not rows:
            continue
        for fmt in re.finditer(r'format\((\$\w+\$)\s*(CREATE VIEW .*?)\1,\s*(.*?)\);', loop[2], re.IGNORECASE | re.DOTALL):
            start = loop.start(2) + fmt.start(2)
            line = sql.count('\n', 0, start) + 1
            args = re.sub(r'\([^()]*\)', '', fmt[3]).split(',')
            for row in rows:
                view = fmt[2]
                for column, value in zip(values.group(2, 3), row, strict=True):
                    for index, argument in enumerate(args, 1):
                        if argument.strip() == f'{loop[1]}.{column}':
                            view = view.replace(f'%{index}$I', value)
                if declaration := _DDL.match(view):
                    name = _relation(declaration[2])
                    tables.add(name)
                    for verb, table, read, offset in _references(view):
                        edges.append(_edge(file, line + offset, name, table, verb, read, tables,
                                           via=values[1], section='PostgreSQL schema'))
            sql = sql[:start] + re.sub(r'[^\n]', ' ', fmt[2]) + sql[start + len(fmt[2]):]
        combined = re.search(r"format\('TABLE ([\w.]+)%I',\s*(\w+)\.(\w+)\)", loop[2])
        output = re.match(rf"\s*'CREATE VIEW ({_NAME})", sql[loop.end():])
        if combined and output and (combined[2], combined[3]) == (loop[1], values[2]):
            name = _relation(output[1])
            tables.add(name)
            for source, _ in rows:
                edges.append(_edge(file, sql.count('\n', 0, loop.end()) + 1, name, combined[1] + source,
                                   'UNION ALL', True, tables, section='PostgreSQL schema'))
    return sql


def _schema_edges(sources, tables):
    triggers: dict[tuple, set[str]] = defaultdict(set)
    edges: list[dict] = []
    files = {}
    for file, sql in sorted(sources.items(), key=lambda pair: 'SET SCHEMA' not in pair[1]):
        files[file] = _SQL_COMMENT.sub(_blank, _archive_views(file, sql, tables, edges))
    yield from edges
    for sql in files.values():
        _transitions(sql, triggers)
    loops = list(_loop_targets(sources))
    for _, _, statement in loops:
        _transitions(statement, triggers)
    for file, sql in files.items():
        for declaration in _DDL.finditer(sql):
            kind, name = declaration[1].upper(), _relation(declaration[2])
            if kind in ('VIEW', 'TABLE'):
                end = sql.find(';', declaration.end())
                if end < 0:
                    end = len(sql)
                if kind == 'TABLE' and not re.search(r'\bAS\s+SELECT\b', sql[declaration.end():end], re.IGNORECASE):
                    continue
            elif kind in ('FUNCTION', 'PROCEDURE'):
                delim = re.search(r'\bAS\s+(\$\w*\$)', sql[declaration.end():], re.IGNORECASE)
                if not delim:
                    continue
                end = sql.find(delim[1], declaration.end() + delim.end())
                if end < 0:
                    raise ValueError(f"Unterminated routine {name} in {file}")
                name += '()'
                for src, n, statement in loops:
                    if src == file and sql.count('\n', 0, declaration.start()) < n <= sql.count('\n', 0, end) + 1:
                        for verb, table, read, offset in _references(statement):
                            yield _edge(file, n + offset, name, table, verb, read, tables, section="PostgreSQL schema")
            else:
                continue
            line = sql.count('\n', 0, declaration.start()) + 1
            for verb, table, read, offset in _references(sql[declaration.start():end]):
                attached = triggers.get((name, table.lower()))
                if table == "public." and 'TG_TABLE_NAME' in sql[declaration.start():end]:
                    attached = {t for (fn, _), targets in triggers.items() if fn == name for t in targets}
                for target in sorted(attached or {table}):
                    yield _edge(file, line + offset, name, target, verb, read, tables, section="PostgreSQL schema",
                                via=f'trigger {table}' if attached else '')


def _constant(name, owner, scope, constants):
    key = name.removesuffix('.name')
    for qualified in (f'{owner}.{scope}.{key}', f'{owner}.{key}', key):
        choices = constants.get(qualified)
        if choices is not None:
            if len(choices) != 1:
                return None
            value = next(iter(choices))
            if value.endswith('.name'):
                table = constants.get(value[:-5], set())
                return next(iter(table)) if len(table) == 1 else None
            return value.strip('"')
    return None


def _resolve(raw, owner, scope, constants):
    return _PLACEHOLDER.sub(lambda m: _constant(m[1] or m[2], owner, scope, constants) or m[0], raw)


def _call_argument(args, parameter, index):
    """Match a simple named argument before falling back to a positional one."""
    for arg in args:
        name, equals, value = arg.partition('=')
        if equals and name.strip() == parameter:
            return value.strip()
    if index < len(args) and not re.match(r'\s*\w+\s*=', args[index]):
        return args[index].strip()
    return ''


def _arguments(function, parameter, calls, parameters, constants, selectors, open_inputs, seen=()):
    """Trace simple calls. None marks a path that could supply another relation."""
    parameter = parameter.removesuffix('.name')
    if function in seen or parameter not in parameters.get(function, {}):
        yield None
        return
    if not calls[function] or selectors.get(('references', *function)) != len(calls[function]):
        open_inputs.add('.'.join(function) + '(' + parameter + ')')
        yield None
    index = list(parameters[function]).index(parameter)
    for caller, file, line, args in calls[function]:
        argument = _call_argument(args, parameter, index)
        if not argument:
            yield None
            continue
        if re.fullmatch(r'"[\w.]+"', argument):
            yield file, line, '.'.join(caller), argument.strip('"')
        elif keys := selectors.get((caller[0], 'keys:' + caller[1], argument)):
            for key in keys:
                yield (file, line, '.'.join(caller), key.strip('"')) if key else None
        elif value := _constant(argument, caller[0], caller[1], constants):
            yield file, line, '.'.join(caller), value
        else:
            yield from _arguments(caller, argument, calls, parameters, constants, selectors, open_inputs, (*seen, function))


def _routes(raw, owner, scope, constants, selectors):
    """Resolve only supplied branch values. The condition, not the scanner, chooses at runtime."""
    table = _resolve(raw, owner, scope, constants)
    if choice := _CHOICE.fullmatch(table.removeprefix('$' + '{').removesuffix('}')):
        key = table
    elif param := _PLACEHOLDER.search(table):
        key = param[0]
        choice = selectors.get((owner, scope, param[1] or param[2]))
    else:
        yield table, ''
        return
    if isinstance(choice, re.Match):
        options = [(choice[2], choice[1]), (choice[3], 'else ' + choice[1])]
    elif isinstance(choice, list):
        options = [(v, 'declared selection') for v in choice]
    else:
        yield table, ''
        return
    for option, via in options:
        if option.startswith('"'):
            resolved = option.strip('"')
        elif call := re.fullmatch(r'(\w+)\((\w+)\)', option):
            branch = selectors.get(('projection', call[1], call[2]))
            if isinstance(branch, tuple) and (name := _constant(call[2], owner, scope, constants)):
                expression = branch[1].replace('$' + '{' + branch[0] + '.name}', name)
                if expression.startswith('('):
                    for _, candidate, read, _ in _references(expression):
                        if read:
                            yield candidate, 'runtime ' + via + ' via ' + option
                    continue
                resolved = expression
            else:
                resolved = None
        elif '$' in option:
            resolved = option
        else:
            resolved = _constant(option, owner, scope, constants)
        yield table.replace(key, resolved) if resolved else table, 'runtime ' + via


def _projectors(root, server, selectors):
    """Resolve the inherited SQL table from a concrete upload service and its source enum."""
    bindings = {}
    exports = {}
    registries: dict[str, dict[str, str]] = defaultdict(dict)
    active = defaultdict(set)
    for model in (root / 'chronicle-models/src/main/kotlin').rglob('*CollectionSource.kt'):
        for entry in re.finditer(r'^\s*(\w+)\(\s*\n(.*?)^\s*\),', model.read_text(), re.MULTILINE | re.DOTALL):
            if table := re.search(r'\btable\s*=\s*"(\w+)"', entry[2]):
                symbol = f'{model.stem}.{entry[1]}'
                bindings[symbol] = table[1]
                if export := re.search(r'\bexportType\s*=\s*\w+\.(\w+)', entry[2]):
                    exports[symbol] = export[1]
                privacy = re.search(r'\bprivacyClass\s*=\s*CollectionPrivacyClass\.(\w+)', entry[2])
                if privacy and re.search(r'\bactive\s*=\s*true', entry[2]):
                    active[model.stem].add((privacy[1], table[1]))
    for path in (server / 'kotlin').rglob('*SourceTables.kt'):
        code = _KOTLIN_COMMENT.sub(_blank, path.read_text())
        if 'PostgresTableDefinition(checkNotNull(source.table)' in code:
            registry = re.search(r'val\s+BY_SOURCE\b[^=]*=\s*listOf\(([^)]+)\)\.associateBy\s*\{\s*it\.source\s*\}', code)
            members = {entry.strip() for entry in registry[1].split(',')} if registry else set()
            instances = defaultdict(list)
            for key, cls, symbol in re.findall(r'\bval (\w+): (\w+SourceTable)\s*=\s*\2\(\s*([\w.]+)', code):
                if symbol in bindings:
                    bindings[f'{path.stem}.{key}'] = bindings[symbol]
                    instances[cls].append(bindings[symbol])
                    if key in members:
                        registries[path.stem][exports.get(symbol, symbol)] = bindings[symbol]
            for cls, values in instances.items():
                if (re.search(rf'\bclass {cls} internal constructor\(', code)
                        and re.search(r'\bval name: String get\(\) = definition.name', code)
                        and selectors.get(('constructors', '', cls)) == len(values)):
                    selectors['instances', '', cls] = set(values)
    projectors = defaultdict(list)
    for path in (server / 'kotlin').rglob('*UploadService.kt'):
        code = _KOTLIN_COMMENT.sub(_blank, path.read_text())
        for binding in re.finditer(
                r'\bclass (\w+)\([^{}]*?\)\s*:\s*(\w+)<\w+>\(\w+,\s*(\w+SourceTables\.\w+)\)', code):
            if binding[3] in bindings:
                projectors[binding[2]].append((binding[1], bindings[binding[3]], path.relative_to(root).as_posix(),
                                               code.count('\n', 0, binding.start(2)) + 1))
    return projectors, active, registries


def _projections(provider, method, scopes, selectors, constants):
    implementation = scopes.get((provider, method), '')
    default = re.search(r'else\s*->\s*if\s*\([^;]+?"([\w.]+)\$\{table\.name\}"', implementation)
    modern = {}
    for (role, helper, symbol), value in selectors.items():
        if role != 'projection' or helper != method:
            continue
        if name := _constant(symbol, provider, '', constants):
            expression = value[1].replace('$' + '{' + value[0] + '.name}', name)
            modern[name] = ([t for _, t, read, _ in _references(expression) if read]
                            if expression.startswith('(') else [expression])
    return default, modern


def _asset_choices(scopes, constants, registries, selectors):
    """Use the mode branches and the layout overload, including the registry's stream exclusions."""
    result: dict[str | None, list[tuple[str, str]]] = defaultdict(list)
    for (owner, field), body in scopes.items():
        if 'ParticipantDataAsset(' not in body:
            continue
        modes = scopes.get((owner, 'assetsFor'), '')
        applicable = [key for key, expression in re.findall(r'DataDeletionMode\.(\w+)\s*->\s*([^\n]+)', modes)
                      if re.search(rf'\b{field}\b', expression)]
        layout = selectors.get(('layout', owner, 'assetsFor'), '')
        ignored = re.search(r'filterNot\s*\{\s*it.id in (\w+)', layout)
        excluded = scopes.get((owner, ignored[1]), '') if ignored else ''
        removed = set(re.findall(r'"([\w-]+)"', excluded))
        if not applicable or not ignored or not excluded:
            result[None].append(('', 'assetsFor branches are not fully resolved'))
        condition = ' or '.join(applicable) or field
        count = 0
        for asset in re.finditer(r'ParticipantDataAsset\(\s*"([\w-]+)",\s*("[\w.]+"|[\w.]+)\s*(?=[,)])'
                                 r'(?:,\s*(?:participantScope\s*=\s*)?ParticipantScope\.(\w+))?', body):
            count += 1
            name = asset[2].strip('"') if asset[2].startswith('"') else _constant(asset[2], owner, '', constants)
            if not name:
                result[asset[3]].append(('', f'unknown table for {asset[1]}'))
                continue
            result[asset[3]].append((name, f'V17 {condition}'))
            if asset[1] not in removed:
                modern = selectors.get(('asset', owner, asset[1]), name)
                result[asset[3]].append((modern, f'PG19 {condition}'))
        for source in re.findall(r'(\w+)\.BY_SOURCE\.values\.map\b', body):
            count += 1
            if not registries[source]:
                result[None].append(('', f'{source}.BY_SOURCE is not resolved'))
            for name in registries[source].values():
                result[None].append((name, f'V17 {condition}'))
                if f'{source}.BY_SOURCE' not in excluded:
                    result[None].append((name, f'PG19 {condition}'))
        if count != body.count('ParticipantDataAsset('):
            result[None].append(('', 'dynamic participant asset'))
    return result


def _participant_actions(scopes, calls, assets, tables, edges):
    """Follow the COUNT and DELETE request through the JDBC wrapper to the registry SQL."""
    for (owner, method), body in scopes.items():
        operation = re.search(r'(\w+): ParticipantAssetOperation', body)
        if not operation or ' FROM ${asset.tableName}' not in body:
            continue
        verbs = dict(re.findall(r'ParticipantAssetOperation\.(\w+)\s*->\s*"([^"]+)"', body))
        for (provider, helper), sql in scopes.items():
            if f'{owner}.{method}(asset, action)' not in sql:
                continue
            for wrapper, code in scopes.items():
                if f'prepareStatement({helper}(asset, action,' not in code:
                    continue
                for caller, file, line, args in calls[wrapper]:
                    if len(args) < 4:
                        continue
                    action = verbs.get(args[3].strip().removeprefix('ParticipantAssetOperation.'))
                    if action not in ('SELECT COUNT(*)', 'DELETE'):
                        continue
                    choices: dict[str, set[str]] = defaultdict(set)
                    for group in assets.values():
                        for name, condition in group:
                            choices[name].add(condition)
                    for name, conditions in choices.items():
                        via = ', '.join(sorted(conditions))
                        edges.append(_edge(file, line, '.'.join(caller), name or '${asset.tableName}', action + ' FROM',
                                           action.startswith('SELECT'), tables,
                                           via=f'runtime {via} through {provider}.{helper}'))


def _record_tables(scopes, schema):
    """Follow the resource and projection matcher that implement recordTable."""
    bindings = [owner for (owner, method), body in scopes.items() if method == 'recordTable'
                and re.search(r'=\s*recordTables\.getValue\(export\)\s*$', body)]
    if len(bindings) != 1:
        return {}
    source = scopes.get((bindings[0], 'recordTables'), '')
    resource = re.search(r'val\s+(\w+)\s*=\s*storageSql\("([\w/.-]+)"\)', source)
    matcher = re.search(r'Regex\("""(.*?)"""\)\s*\.findAll\((\w+)\)\.associate\s*\{\s*'
                        r'it\.groupValues\[1\] to it\.groupValues\[2\]\s*\}', source)
    if not resource or not matcher or resource[1] != matcher[2]:
        return {}
    # Accept only the two simple name captures and a bounded statement body.
    pattern = matcher[1]
    if not re.fullmatch(r'(?:[\w ]|\\[.n])+\(\\w\+\)[\w ]+\[\^;\]\+\?(?:[\w ]|\\[.n])+\(\\w\+\)(?:[\w ]|\\[.n])+', pattern):
        return {}
    sql = schema.get('chronicle-server/src/main/resources/db/' + resource[2], '')
    return dict(re.findall(pattern, sql))


def _modern_receipts(owner, method, stores, names, scopes, constants, calls, selectors, options, edges, schema):
    """Route registry members through the selected helper's filter and physical table lookup."""
    for (cls, helper), sites in calls.items():
        if cls != owner:
            continue
        sql = scopes.get((cls, helper), '')
        if 'List<ResearchStore>' not in sql:
            continue
        for caller, file, line, args in sites:
            if caller != (owner, method) or not args or args[0].strip() != stores:
                continue
            edges.append({'section': 'PostgreSQL', 'from': f'{owner}.{helper}', 'to': f'{owner}.{method}',
                          'when': 'Receipt query', 'effect': 'Uses the selected research stores',
                          'file': file, 'line': line, 'kind': 'call'})
            lookup = re.search(r'\bFROM\s+((?:public\.)?\$\{recordTable\(store\.table\)\})', sql)
            if not lookup:
                continue
            choices = options[owner, helper, lookup[1]]
            filters = re.search(r'stores\.filterNot\s*\{([^{}]+)\}\.joinToString', sql)
            skipped = set()
            if not filters:
                choices[''].add('unknown receipt filter')
                continue
            for condition in filters[1].split('||'):
                test = re.fullmatch(r'\s*it\.table\s*==\s*("[\w.]+"|[\w.]+)\s*', condition)
                token = test[1] if test else ''
                name = token.strip('"') if token.startswith('"') else _constant(token, owner, '', constants)
                if name:
                    skipped.add(name)
                else:
                    choices[''].add('unknown receipt exclusion')
            physical = _record_tables(scopes, schema)
            for name, platforms in names.items():
                if name not in skipped:
                    target = physical.get(name, '')
                    choices[target].add(f'PG19 {name} via {", ".join(sorted(platforms))}')
            if unresolved := options[owner, method, 'store.table'].get(''):
                choices[''].update(unresolved)
            sensor = re.search(r'stores\.none\s*\{\s*it\.table == "(\w+)"\s*\}\) "" else """(.*?)"""', sql, re.DOTALL)
            if sensor:
                context = ' or '.join(sorted(names.get(sensor[1], ())))
                selectors['receipt', owner, sensor[2]] = f'PG19 {context} {sensor[1]}' if context else None


def _registry_options(scopes, constants, registries, active, tables, selectors, calls, edges, schema):
    """Expand possible targets of the registry-driven SQL templates, not observed runtime calls."""
    options: dict[tuple, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    assets = _asset_choices(scopes, constants, registries, selectors)
    _participant_actions(scopes, calls, assets, tables, edges)
    collections: dict[str, set[str]] = defaultdict(set)
    known_calls: Counter[str] = Counter()
    for (owner, _), body in scopes.items():
        if 'CollectionExportDefinition(' in body and 'mapOf(' in body:
            collection = collections[owner]
            for symbol in re.findall(r'CollectionExportDefinition\(\s*(\w+)\s*\)', body):
                if name := _constant(symbol, owner, '', constants):
                    collection.add(name)
                    known_calls[owner] += 1
            known_calls[owner] += len(re.findall(r'CollectionExportDefinition\(\s*\w+,\s*\w+::\w+', body))
            for source in re.findall(r'(\w+)\.BY_SOURCE\.values\.associate\s*\{[^{}]+CollectionExportDefinition'
                                     r'\(\w+\.definition\)', body):
                collection.update(registries[source].values())
                if registries[source]:
                    known_calls[owner] += 1
        elif re.search(r'\breturn CollectionExportDefinition\(\w+\)\s*\{', body):
            known_calls[owner] += 1  # A custom lambda never enters the default SQL.
    for (owner, method), body in scopes.items():
        if 'assetsFor(' in body:
            filters = re.findall(r'participantScope == ParticipantScope\.(\w+)', body)
            for scope in filters:
                choices = options[owner, method, 'asset.tableName']
                for name, condition in assets[scope]:
                    choices[name].add(f'{scope} {condition}')
                for name, condition in assets[None]:
                    if not name:
                        choices[''].add(condition)
            if 'map(ParticipantDataAsset::tableName)' in body:
                skip = set(re.findall(r'participantScope != ParticipantScope\.(\w+)', body))
                choices = options[owner, method, 'table']
                for scope, values in assets.items():
                    if scope not in skip:
                        for name, condition in values:
                            choices[name].add(condition)
                controls = re.search(r'\((\w+)\s*\+\s*\w+\s*\.filter\s*\{[^}]+\}\s*\.map\(ParticipantDataAsset::tableName\)', body)
                if controls and (lists := re.search(rf'val\s+{controls[1]}\s*=\s*if\s*.*?listOf\(([^)]*)\)'
                                                    r'\s*else listOf\(([^)]*)\)', body)):
                    for layout, entries in zip(('PG19', 'V17'), lists.groups(), strict=True):
                        if not re.fullmatch(r'(?:\s*"[\w.]+"\s*,?)+\s*', entries):
                            choices[''].add(f'{layout} control list contains an expression')
                        for name in re.findall(r'"([\w.]+)"', entries):
                            choices[name].add(f'{layout} {controls[1]}')
                elif controls:
                    choices[''].add('unknown control list')
        if projection := re.search(r'val\s+(\w+)\s*=\s*if \(modern\) (\w+)\(table\) else table.name', body):
            for provider, collection in collections.items():
                default, modern = _projections(provider, projection[2], scopes, selectors, constants)
                choices = options[owner, method, projection[1]]
                for name in collection:
                    choices[name].add('V17 collection table')
                    for target in modern.get(name, [default[1] + name] if default else []):
                        choices[_relation(target)].add(f'PG19 {projection[2]}({name})')
                if (not default or not selectors.get(('internal', '', owner))
                        or selectors.get(('constructors', '', owner)) != known_calls[provider] + 1):
                    choices[''].add('Additional constructor inputs or export branches are not resolved')
            for caller, file, n, _ in calls[owner, method]:
                # The selected value can use the default rows lambda, a bound method or a factory's override.
                registry = scopes.get((caller[0], selectors.get(('mapCall', file, n))), '')
                code = _KOTLIN_COMMENT.sub(_blank, registry)
                targets = {(owner, method)}
                targets.update(re.findall(rf'\b{owner}\(\s*[\w.]+,\s*(\w+)::(\w+)', code))
                for factory in re.findall(r'\bto\s+(\w+)\(', code):
                    if re.search(rf'\b{owner}\([^)]*\)\s*\{{', scopes.get((caller[0], factory), '')):
                        targets.add((caller[0], factory))
                for target in sorted(targets):
                    known = target in scopes
                    edges.append({'section': 'PostgreSQL', 'to': '.'.join(caller),
                                  'from': ('' if known else 'Unresolved: ') + '.'.join(target),
                                  'when': 'Export selection', 'effect': 'Calls the selected rows projection',
                                  'file': file, 'line': n, 'kind': 'call' if known else 'unresolved'})
        if 'RESEARCH_STORES.getValue(' in body:
            registry = scopes.get((owner, 'RESEARCH_STORES'), '')
            if subset := re.search(r'if \(\w+\) (\w+) else RESEARCH_STORES\.getValue', body):
                registry += scopes.get((owner, subset[1]), '')
            modern_only = set()
            if guard := re.search(r'it.table !in (\w+)\.(\w+)', body):
                modern_only.update(re.findall(r'"(\w+)"', scopes.get(guard.groups(), '')))
            exclude = re.findall(r'privacyClass != CollectionPrivacyClass\.(\w+)', scopes.get((owner, 'researchTables'), ''))
            choices = options[owner, method, 'store.table']
            names: dict[str, set[str]] = defaultdict(set)
            if not guard or not exclude:
                choices[''].add('research layout or privacy filter is not fully resolved')
            for platform, model in re.findall(r'\b\w+\.(\w+)\s+to\s+researchTables\((\w+)\.activeSources\)'
                                              r'\.map\s*\{\s*ResearchStore\(it\)\s*\}', registry):
                if not active[model]:
                    choices[''].add(f'no active source definitions for {model}')
                for privacy, name in active[model]:
                    if privacy not in exclude:
                        names[name].add(platform)
            for token in re.findall(r'ResearchStore\(\s*([^,)\s]+)', registry):
                if token == 'it':
                    continue
                name = token.strip('"') if re.fullmatch(r'"[\w.]+"', token) else _constant(token, owner, '', constants)
                if name:
                    names[name].add('explicit store')
                else:
                    choices[''].add(f'unresolved research store {token}')
            for name, platforms in names.items():
                context = ' or '.join(sorted(platforms))
                if name not in modern_only:
                    choices[name].add(f'V17 {context}')
            if stores := re.search(r'val\s+(\w+)\s*=.*?RESEARCH_STORES\.getValue\(', body):
                _modern_receipts(owner, method, stores[1], names, scopes, constants, calls, selectors, options, edges, schema)
    return options


def _availability(scopes, calls, constants, selectors, registries, tables, handled, reasons):
    """Follow the export picker through rowsFor → exportRows → hasRows, separately per layout."""
    for function, method_body in scopes.items():
        guard = re.search(r'if \(table\.name in (\w+)\.(\w+)\)', method_body)
        projection = re.search(r'modernSql\s*=\s*".*?\$\{(\w+)\(table\)\}', method_body)
        if not guard or not projection:
            continue
        provider = guard[1]
        modern_only = set(re.findall(r'"(\w+)"', scopes.get((provider, guard[2]), '')))
        registry = scopes.get((provider, 'COLLECTION_EXPORTS'), '')
        collection = {}
        for key, symbol in re.findall(r'\b\w+\.(\w+)\s+to\s+CollectionExportDefinition\(\s*(\w+)', registry):
            if name := _constant(symbol, provider, '', constants):
                collection[key] = name
        collection.update(re.findall(r'\b\w+\.(\w+)\s+to\s+"(\w+)"', registry))
        for source in re.findall(r'(\w+)\.BY_SOURCE\.values\.associate\b', registry):
            collection.update(registries[source])
        default, modern = _projections(provider, projection[1], scopes, selectors, constants)
        implementation = scopes.get((provider, projection[1]), '')
        fallback = re.search(r'else\s+(table\.name|"[\w.]+")\s*\}\s*$', implementation)
        if (re.search(r'\bpublic fun \w+\(', method_body)
                and re.search(r'\btable:\s*PostgresTableDefinition\b', method_body)):
            external = f'Public {".".join(function)} accepts an external PostgresTableDefinition'
            reasons[function[0], function[1], '${table.name}'] = (
                f'V17 legacy table.name unless listed in {guard[2]}. {external}. Known callers are traced separately')
            detail = ('falls back to the supplied table.name' if fallback and fallback[1] == 'table.name'
                      else 'has an open relation input')
            reasons[function[0], function[1], '${' + projection[1] + '(table)}'] = (
                f'PG19 modern {projection[1]} {detail}. {external}. Known callers are traced separately')
        for caller, src, line, args in calls[function]:
            argument = _call_argument(args, 'table', 1)
            if not argument:
                continue
            code = scopes[caller]
            operation = '.'.join(function)
            via = argument
            condition = 'Stored rows required'
            types_for: dict[str, list[str]] = defaultdict(list)
            lookup = re.search(r'in (\w+) \|\| (\w+)\((?P<type>\w+)\)\.let\s*\{\s*(\w+)\s*->', code)
            helper = scopes.get((caller[0], lookup[2]), '') if lookup and argument == lookup[4] + '.table' else ''
            if lookup and (dispatch := re.search(rf'=\s*{provider}\.(\w+)\(', helper)):
                exclude = set(re.findall(r'\w+\.(\w+)', scopes.get((caller[0], lookup[1]), '')))
                mapping = scopes.get((provider, dispatch[1]), '')
                entries = dict(collection) if 'COLLECTION_EXPORTS[' in mapping else {}
                for labels, token in re.findall(
                        r'((?:\w+\.\w+,?\s*)+)->\s*ExportRows\((?:PostgresTableDefinition\()?("[\w.]+"|[\w.]+)', mapping):
                    name = token.strip('"') if token.startswith('"') else _constant(token, provider, '', constants)
                    if name:
                        entries.update(dict.fromkeys(re.findall(r'\w+\.(\w+)', labels), name))
                for label, value in entries.items():
                    if label not in exclude:
                        types_for[value].append(label)
                choices = set(types_for)
                if choices:
                    family = f'{caller[0]}.{lookup[2]}({lookup["type"]})'
                    via = family
                    feature = re.search(r'if \(([\w.]+) in modules\) \w+ else \{\s*\w+\.filter', code)
                    if feature:
                        condition = f'{feature[1]} absent, type outside {lookup[1]}'
                    detail = (f'Offered export type selected via {provider}.{dispatch[1]}, '
                              f'excluding {lookup[1]}. The study determines which types need a row probe')
                    picker = (caller[0], lookup[2])
                    for source, destination, offset in (
                        ((provider, dispatch[1]), picker, dispatch.start(1)),
                        (picker, caller, lookup.start(2)),
                    ):
                        if ('location', *destination) not in selectors:
                            continue
                        path, start = selectors['location', *destination]
                        yield {'section': 'PostgreSQL', 'from': '.'.join(source), 'to': '.'.join(destination),
                               'when': condition, 'effect': detail, 'file': path,
                               'line': start + scopes[destination].count('\n', 0, offset), 'kind': 'call'}
                    if choices - modern_only:
                        yield _edge(src, line, operation, f'{family} except {guard[2]}', 'V17', True, tables,
                                    runtime=detail)
                    if default and fallback:
                        yield _edge(src, line, operation, f'{family} via {projection[1]}', 'PG19', True, tables,
                                    runtime=detail)
            elif inline := re.fullmatch(r'PostgresTableDefinition\(\s*"([\w.]+)"\s*\)', argument):
                choices = {inline[1]}
            elif direct := _constant(argument, caller[0], caller[1], constants):
                choices = {direct}
                feature = re.search(rf'([\w.]+) in modules \|\|\s*\w+\.{function[1]}\(\w+,\s*{re.escape(argument)}\)', code)
                if feature:
                    condition = f'{feature[1]} absent'
            else:
                choices = set()
            if not choices:
                via = 'an unresolved table supplied by ' + argument
            yield {'section': 'PostgreSQL', 'from': operation, 'to': '.'.join(caller),
                   'when': condition, 'effect': f'Probes {via} through {operation}',
                   'file': src, 'line': line, 'kind': 'call'}
            for name in sorted(choices):
                handled.add((function, src, line))
                selected = ' for ' + ', '.join(sorted(types_for[name])) if name in types_for else ''
                if name not in modern_only:
                    yield _edge(src, line, '.'.join(caller), name, 'V17', True, tables, via=operation + selected)
                replacement = '$' + '{' + projection[1] + '(table)}'
                if name in collection.values() and default:
                    replacement = default[1] + name
                elif fallback:
                    replacement = name if fallback[1] == 'table.name' else fallback[1].strip('"')
                for target in modern.get(name, [replacement]):
                    yield _edge(src, line, '.'.join(caller), target, 'PG19', True, tables,
                                via=f'{operation} through {provider}.{projection[1]}({name}){selected}')


def _study_candidates(column, excluded, schema):
    """Only source-declared base tables with the discovered column can be candidates."""
    added: set[str] = set()
    declared = set()
    for file, source in schema.items():
        if not file.startswith("chronicle-server/"):
            continue
        sql = _SQL_COMMENT.sub(_blank, source)
        added.update(_relation(name) for name in re.findall(
            rf'\bALTER TABLE (?:ONLY )?({_NAME})\s+ADD (?:COLUMN )?(?:IF NOT EXISTS )?"?{column}"?\s+\w',
            sql, re.IGNORECASE))
        for match in _DDL.finditer(sql):
            table = _relation(match[2])
            spelling = match[2].split('.')[-1]
            if (match[1].upper() != 'TABLE' or table in excluded or not re.fullmatch(r'[a-z][a-z0-9_]*', table)
                    or (spelling.startswith('"') and spelling.strip('"') != table)):
                continue
            declared.add(table)
            body = sql[match.end():].partition(';')[0].strip()
            if not body.startswith('('):
                continue
            # Strip nested constraints such as REFERENCES study(study_id) before splitting the columns.
            while re.search(r'\([^()]*\)', body[1:]):
                body = '(' + re.sub(r'\([^()]*\)', '', body[1:])
            if re.search(rf'(?:^\(|,)\s*"?{column}"?\s+\w', body, re.IGNORECASE):
                added.add(table)
    return declared & added


def _discovered_family(owner, code, scopes, callee, schema):
    """Check both the discovery query and the identifier guard on the count path."""
    column = re.search(r"\.column_name\s*=\s*'(\w+)'", code)
    exclusion = re.search(r'\btableName !in (\w+)', code)
    check = re.search(r'check\((\w+)\.matches\(tableName\)', code)
    if not (column and exclusion and check and ".table_type = 'BASE TABLE'" in code
            and ".table_schema = current_schema()" in code and "add(tableName)" in code
            and 'Regex("^[a-z][a-z0-9_]*$")' in scopes.get((owner, check[1]), '')):
        return None
    expected = f'{check[1]}.matches(tableName) && tableName !in {exclusion[1]}'
    if not any(expected in scopes.get((owner, guard), '') for guard in re.findall(
            r'\b(\w+)\(tableName\)', scopes[callee].partition('prepareStatement')[0])):
        return None
    exclusions = scopes.get((owner, exclusion[1]), '')
    if not re.search(r'=\s*setOf\((?:\s*"\w+",?)*\s*\)\s*$', exclusions):
        return None
    names = _study_candidates(column[1], set(re.findall(r'"(\w+)"', exclusions)), schema)
    return (f'current_schema().{{base table with {column[1]}}}',
            f'Live information_schema.columns filtered by {check[1]} and {exclusion[1]}', names)


def _discovery(scopes, calls, edges, schema, options, selectors):
    """A database discovery result is a SQL identifier, not a static list of schema tables."""
    reasons = {}
    families = {}
    counts: Counter[str] = Counter()
    for (_, method), uses in calls.items():
        counts[method] += len(uses)
    matched: Counter[str] = Counter()
    for (owner, discovery), code in scopes.items():
        if 'FROM information_schema.columns' not in code or 'current_schema()' not in code:
            continue
        for (_, name), uses in calls.items():
            for caller, src, line, args in uses:
                body = scopes[caller]
                loop = re.search(rf'\b{discovery}\(\w+\)\.forEachIndexed\s*\{{\s*\w+,\s*(\w+)\s*->', body)
                if not loop or len(args) < 2 or args[1].strip() != loop[1]:
                    continue
                callee = (owner, name)
                if callee not in scopes:
                    continue
                for factory in re.findall(r'prepareStatement\((\w+)\(', scopes[callee]):
                    for user, file, number, parameter in calls.get((owner, factory), ()):
                        if user != callee or parameter[0].strip() != args[1].strip():
                            continue
                        reasons[owner, factory] = f'{discovery} reads the live schema from information_schema.columns'
                        relation = next(iter(re.findall(r'\b(\w+): String', scopes[owner, factory])), None)
                        if relation and (family := _discovered_family(owner, code, scopes, callee, schema)):
                            choices = options[owner, factory, relation]
                            for table in family[2]:
                                choices[table].add(f'possible base table via {discovery}')
                            choices[''].add(reasons[owner, factory])
                            matched[name] += 1
                            if (matched[name] == counts[name] and counts[factory] == 1
                                    and all(scopes[owner, fn].startswith('internal fun ')
                                            and not selectors.get(('methodRef', '', fn)) for fn in (name, factory))):
                                families[owner, factory, relation] = family[:2]
                        for source, dest, path, n in (((owner, discovery), (owner, factory), src, line),
                                                      ((owner, factory), callee, file, number),
                                                      (callee, caller, src, line)):
                            edges.append({'section': 'PostgreSQL', 'from': '.'.join(source), 'to': '.'.join(dest),
                                          'when': 'Runtime discovery', 'effect': f'Uses the table name from {discovery}',
                                          'file': path, 'line': n, 'kind': 'call'})
    return reasons, families


def _projector_family(open_inputs, bindings, calls, selectors, tables):
    """Bound only internal projectors whose table arguments are all accounted for."""
    if len(open_inputs) != 1 or bindings.count(None) != 1:
        return None
    name = next(iter(open_inputs))
    entry = re.fullmatch(r'(\w+)\.(\w+)\(table\)', name)
    if not entry:
        return None
    count = selectors.get(('module', *entry.groups()))
    if not count or count != len(calls[entry.groups()]):
        return None
    if any(_relation(binding[3]) not in tables for binding in bindings if binding):
        return None
    return name


def _operations(readers, literals, constants, calls, parameters, selectors, fragments,
                tables, projectors, options, reasons, handled, families):
    sql_helpers = {(owner, method) for _, _, owner, method, _, _ in literals if method}
    prefixes: dict[tuple, list[set[str]]] = defaultdict(list)
    for _, _, owner, _, _, sql in literals:
        for helper_call in _SQL_CALL.finditer(sql):
            prefix = sql[:helper_call.start()]
            introduced = {alias.lower() for alias in _FRAGMENT.findall(prefix)}
            for reference in _PLACEHOLDER.finditer(prefix):
                introduced.update(fragments.get((owner, reference[1] or reference[2]), ()))
            prefixes[owner, helper_call[1]].append(introduced)
    for key, call_sites in prefixes.items():
        fragments[key].update(set.intersection(*call_sites))
    for file, line, owner, method, prop, sql in literals:
        branch = selectors.get(('receipt', owner, sql), '')
        if branch is None:
            continue
        cleaned = _SQL_COMMENT.sub(_blank, sql)
        if not re.search(r'\b(?:SELECT|DELETE|UPDATE|INSERT|TRUNCATE)\s|^\s*(?:FROM|JOIN)\s', cleaned, re.IGNORECASE):
            continue
        operations = {f'{owner}.{method}'} if method else readers[owner, prop]
        ctes = set(fragments.get((owner, method or prop), ()))
        for name in re.findall(r'\$\{?([\w.]+)', cleaned):
            qualifier, _, key = name.rpartition('.')
            ctes.update(fragments.get((qualifier or owner, key), ()))
        for verb, raw, read, offset in _references(cleaned):
            if read and raw.lower() in ctes:
                continue
            helper = _SQL_CALL.fullmatch(raw)
            indirect = (owner, helper[1]) if helper else selectors.get((owner, method, raw.lstrip('$')))
            if isinstance(indirect, tuple) and indirect in sql_helpers and raw.startswith('$'):
                for operation in operations:
                    yield {'section': 'PostgreSQL', 'from': '.'.join(indirect), 'to': operation,
                           'when': verb, 'effect': 'Uses SQL returned by ' + '.'.join(indirect),
                           'file': file, 'line': line + offset, 'kind': 'call'}
                continue
            reason = (f'Open input through {owner}.{method} passed to {helper[1]}({helper[2]}). '
                      'Known callers are traced separately') if helper else ''
            reason = reasons.get((owner, method, raw), reasons.get((owner, method), reason))
            selector = _PLACEHOLDER.fullmatch(raw)
            if selector or (owner, method, raw) in options:
                key = owner, method, (selector[1] or selector[2]) if selector else raw
                choices = options.get(key, {})
                for candidate in sorted(name for name in choices if name):
                    for operation in operations:
                        yield _edge(file, line + offset, operation, candidate, verb, read, tables,
                                    via='runtime selection ' + ', '.join(sorted(choices[candidate])))
                if key in families:
                    family, detail = families[key]
                    for operation in operations:
                        yield _edge(file, line + offset, operation, family, verb, read, tables, runtime=detail)
                    continue
                if choices and '' not in choices:
                    continue
                if '' in choices:
                    reason = ', '.join(sorted(choices['']))
            for table, via in _routes(raw, owner, method or prop, constants, selectors):
                if table == '$' + '{table.name}':
                    if projectors.get(owner):
                        reason = 'Constructor supplies the table, concrete upload services are shown separately'
                    for cls, relation, src, number in projectors.get(owner, ()):
                        for operation in operations:
                            yield _edge(src, number, cls + '.' + operation.split('.')[-1], relation, verb, read,
                                        tables, via=operation)
                    source_type = selectors.get(('type', owner, 'table'))
                    bounded = selectors.get(('instances', '', source_type))
                    if bounded and bounded == {p[1] for p in projectors.get(owner, ())}:
                        continue
                if method and (param := _PLACEHOLDER.search(table)):
                    argument = (param[1] or param[2]).split('.')[0]
                    if not reason and argument in parameters.get((owner, method), ()):
                        reason = f'Parameter {argument} is supplied at runtime, only simple caller arguments are traced'
                    open_inputs: set[str] = set()
                    bindings = list(_arguments((owner, method), param[1] or param[2],
                                               calls, parameters, constants, selectors, open_inputs))
                    if open_inputs and (owner, method) not in reasons and (owner, method, raw) not in reasons:
                        reason = f'Open input through {", ".join(sorted(open_inputs))}. Known callers are traced separately'
                    for binding in bindings:
                        if binding is None:
                            continue
                        src, number, caller, value = binding
                        if ((owner, method), src, number) in handled:
                            continue
                        guard = selectors.get(('guard', file, line))
                        if guard and guard[:2] == (argument, value):
                            target = f'{owner}.{guard[2]}'
                            known = (owner, guard[2]) in sql_helpers
                            yield {'section': 'PostgreSQL', 'from': target if known else 'Unresolved: ' + target,
                                   'to': caller, 'when': f'{argument} == {value}',
                                   'effect': f'Calls {target} via {owner}.{method}',
                                   'file': src, 'line': number, 'kind': 'call' if known else 'unresolved'}
                            continue
                        yield _edge(src, number, caller, table.replace(param[0], value), verb, read, tables,
                                    via=f'{owner}.{method}')
                        for projector, path, n, rows in selectors.get(('secondary', caller, value), ()):
                            yield _edge(path, n, projector, table.replace(param[0], value), verb, read, tables,
                                        via=f'{owner}.{method} through {caller} when {rows} is nonempty')
                    if bindings and None not in bindings:
                        continue
                    if entry := _projector_family(open_inputs, bindings, calls, selectors, tables):
                        detail = f'Upload projector selects the table via {entry} from current internal callers'
                        guard = selectors.get(('guard', file, line))
                        if guard and guard[0] == argument:
                            detail += f', except {guard[1]} handled by {guard[2]}'
                        for operation in operations:
                            yield _edge(file, line + offset, operation, table.replace(param[0], '{' + entry + '}'),
                                        verb, read, tables, runtime=detail)
                        continue
                for operation in operations:
                    yield _edge(file, line + offset, operation, table, verb, read, tables,
                                via=via or branch or (prop if not method else ''), reason=reason)
                if not operations:
                    edge = _edge(file, line + offset, f'Unresolved: {owner}.{prop or "?"}', table, verb, read, tables)
                    yield {**edge, 'kind': 'unresolved', 'effect': 'Unresolved SQL consumer'}


def scan(root: Path) -> list[dict]:
    """Extract a fresh graph. A missing source or failed parser is never a cached result."""
    server = root.resolve() / 'chronicle-server/src/main'
    paths = sorted((server / 'resources/db').rglob('*.sql'))
    paths.extend(p for p in sorted((root.resolve() / 'selfhost').glob('restore*.sql*'))
                 if p.name.endswith(('.sql', '.sql.template')) and not p.with_name(p.name + '.template').exists())
    schema = {p.relative_to(root.resolve()).as_posix(): _SQL_COMMENT.sub(_keep_sql_string, p.read_text()) for p in paths}
    tables = {_relation(match[2]) for sql in schema.values() for match in _DDL.finditer(_SQL_COMMENT.sub(_blank, sql))
              if match[1].upper() in ('TABLE', 'VIEW')}
    if not tables:
        raise ValueError(f"No PostgreSQL schema discovered under {server}")
    # Migration-owned tables can predate application DDL. The privileges declare
    # those names explicitly, including the migration history table.
    for sql in schema.values():
        tables.update(_relation(name) for name in re.findall(
            rf'\b(?:GRANT|REVOKE)\s+[^;]+?\s+ON\s+TABLE\s+({_NAME})\s+(?:FROM|TO)\b',
            _SQL_COMMENT.sub(_blank, sql), re.IGNORECASE))
    readers, literals, constants, calls, parameters, edges, selectors, fragments, scopes = _kotlin(
        root.resolve(), server / 'kotlin', tables, schema)
    edges.extend(_schema_edges(schema, tables))
    projectors, active, registries = _projectors(root.resolve(), server, selectors)
    options = _registry_options(scopes, constants, registries, active, tables, selectors, calls, edges, schema)
    handled: set[tuple] = set()
    reasons, families = _discovery(scopes, calls, edges, schema, options, selectors)
    edges.extend(_availability(scopes, calls, constants, selectors, registries, tables, handled, reasons))
    edges.extend(_operations(readers, literals, constants, calls, parameters, selectors, fragments, tables,
                             projectors, options, reasons, handled, families))
    distinct = {tuple(row.values()): row for row in edges}
    return sorted(distinct.values(), key=lambda row: (row['file'], row['line'], row['from'], row['to'], row['when']))
