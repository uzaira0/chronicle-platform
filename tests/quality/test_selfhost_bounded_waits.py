"""Every wait in the self-host operator tests (tests/selfhost-py/*.py) has a bound.

On 2026-12-07 a run of tests/selfhost-py/test_anonymous_volumes.py started as a background job was
stopped by its shell's two-hour limit: a Compose call without a timeout never returned, and nothing
in the run said where it was waiting. A subprocess call or a wait without a timeout, and a read of
a child's pipe to its end, waits for as long as the child (or anything else holding its pipe) lives.

Flagged, in every tests/selfhost-py/*.py:
- subprocess.run, check_output, call and check_call without `timeout=`. A call that passes
  `**name` counts as bounded only when the same function visibly gives name a timeout:
  `name = {'timeout': ...}`, `name = dict(..., timeout=...)`, `name['timeout'] = ...`,
  `name.setdefault('timeout', ...)` or `name.update(timeout=...)`.
- `.wait()`, `.communicate()` and `.join()` with no arguments and no `timeout=`.
- `.read()`, `.readline()` and `.readlines()` on an attribute named stdout or stderr, and a
  `for` loop over such an attribute.

Exempt: those pipe reads inside a function that the same file passes as `target=` to
`threading.Thread(...)`. A reader thread is bounded by whoever waits for it, which joins it with a
timeout (fixture_ownership.FixtureOwnership._watch, test_anonymous_volumes.StderrLines._read)."""

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SELFHOST_TESTS = ROOT / 'tests/selfhost-py'
SUBPROCESS_CALLS = ('run', 'check_output', 'call', 'check_call')
WAITS = ('wait', 'communicate', 'join')
PIPE_READS = ('read', 'readline', 'readlines')
PIPES = ('stdout', 'stderr')
SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)


def _is_pipe(node):
    return isinstance(node, ast.Attribute) and node.attr in PIPES


def _thread_targets(tree):
    """Names of the functions passed as target= to threading.Thread(...) (or Thread(...))."""
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == 'Thread'
                and isinstance(func.value, ast.Name) and func.value.id == 'threading'
                or isinstance(func, ast.Name) and func.id == 'Thread'):
            continue
        for keyword in node.keywords:
            if keyword.arg == 'target':
                if isinstance(keyword.value, ast.Name):
                    names.add(keyword.value.id)
                elif isinstance(keyword.value, ast.Attribute):
                    names.add(keyword.value.attr)
    return names


def _gives_a_timeout(value):
    """True for `{'timeout': ...}` and `dict(..., timeout=...)`."""
    if isinstance(value, ast.Dict):
        return any(isinstance(key, ast.Constant) and key.value == 'timeout' for key in value.keys)
    return (isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == 'dict'
            and any(keyword.arg == 'timeout' for keyword in value.keywords))


def _builds_with_a_timeout(scope, name):
    """True when scope visibly gives the dict called name a timeout."""
    for node in ast.walk(scope):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == name and node.value is not None \
                        and _gives_a_timeout(node.value):
                    return True
                if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name) \
                        and target.value.id == name and isinstance(target.slice, ast.Constant) \
                        and target.slice.value == 'timeout':
                    return True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == name:
            if node.func.attr == 'setdefault' and node.args and isinstance(node.args[0], ast.Constant) \
                    and node.args[0].value == 'timeout':
                return True
            if node.func.attr == 'update' and any(keyword.arg == 'timeout' for keyword in node.keywords):
                return True
    return False


def _splat_has_a_timeout(value, scope):
    if _gives_a_timeout(value):
        return True
    return isinstance(value, ast.Name) and _builds_with_a_timeout(scope, value.id)


def unbounded_waits(source):
    """(line, description) for each wait in source that has no bound."""
    tree = ast.parse(source)
    readers = _thread_targets(tree)
    found = []

    def visit(node, scope, function):
        if isinstance(node, SCOPES):
            scope = node
            if not isinstance(node, ast.Module):
                function = node.name
        in_reader = function in readers
        if isinstance(node, ast.For) and _is_pipe(node.iter) and not in_reader:
            found.append((node.lineno, f'reads a child\'s {node.iter.attr} to its end'))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            name, owner = node.func.attr, node.func.value
            keywords = {keyword.arg for keyword in node.keywords}
            if isinstance(owner, ast.Name) and owner.id == 'subprocess' and name in SUBPROCESS_CALLS:
                splats = [keyword.value for keyword in node.keywords if keyword.arg is None]
                if 'timeout' not in keywords and not any(_splat_has_a_timeout(splat, scope) for splat in splats):
                    found.append((node.lineno, f'subprocess.{name} without a timeout'))
            elif name in WAITS and not node.args and 'timeout' not in keywords:
                found.append((node.lineno, f'.{name}() without a timeout'))
            elif name in PIPE_READS and _is_pipe(owner) and not in_reader:
                found.append((node.lineno, f'reads a child\'s {owner.attr} to its end'))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, function)

    visit(tree, tree, None)
    return sorted(found)


class SelfhostBoundedWaitTests(unittest.TestCase):
    def test_every_wait_in_the_selfhost_tests_has_a_bound(self):
        modules = sorted(SELFHOST_TESTS.glob('*.py'))
        self.assertTrue(modules, SELFHOST_TESTS)
        unbounded = [f'{path.relative_to(ROOT)}:{line}: {description}'
                     for path in modules for line, description in unbounded_waits(path.read_text())]
        self.assertEqual([], unbounded, '\n' + '\n'.join(unbounded))


class RuleTests(unittest.TestCase):
    """The rule on synthetic sources: each kind it flags, its bounded forms and the reader-thread exemption."""

    def assertFlags(self, source, *descriptions):
        self.assertEqual(list(descriptions), [description for _, description in unbounded_waits(source)])

    def test_subprocess_calls_need_a_timeout(self):
        for name in SUBPROCESS_CALLS:
            with self.subTest(name=name):
                self.assertFlags(f'import subprocess\nsubprocess.{name}(["true"])\n',
                                 f'subprocess.{name} without a timeout')
                self.assertFlags(f'import subprocess\nsubprocess.{name}(["true"], timeout=60)\n')

    def test_a_splatted_dict_counts_only_when_it_visibly_carries_a_timeout(self):
        self.assertFlags('import subprocess\n'
                         'def f(**kwargs):\n'
                         '    subprocess.run(["true"], **kwargs)\n', 'subprocess.run without a timeout')
        self.assertFlags('import subprocess\n'
                         'def f():\n'
                         '    options = {"text": True}\n'
                         '    subprocess.run(["true"], **options)\n', 'subprocess.run without a timeout')
        for built in ('options = {"timeout": 60}', 'options = dict(text=True, timeout=60)',
                      'options = {}; options["timeout"] = 60', 'options = {}; options.setdefault("timeout", 60)',
                      'options = {}; options.update(timeout=60)'):
            with self.subTest(built=built):
                self.assertFlags('import subprocess\n'
                                 'def f():\n'
                                 f'    {built}\n'
                                 '    subprocess.run(["true"], **options)\n')
        self.assertFlags('import subprocess\nsubprocess.run(["true"], **{"timeout": 60})\n')
        # Another function's dict is not visible from here.
        self.assertFlags('import subprocess\n'
                         'def g():\n'
                         '    options = {"timeout": 60}\n'
                         'def f(options):\n'
                         '    subprocess.run(["true"], **options)\n', 'subprocess.run without a timeout')

    def test_waits_need_a_timeout(self):
        for name in WAITS:
            with self.subTest(name=name):
                self.assertFlags(f'process.{name}()\n', f'.{name}() without a timeout')
                self.assertFlags(f'process.{name}(timeout=30)\n')
                self.assertFlags(f'process.{name}(30)\n')
        self.assertFlags('", ".join(names)\n')

    def test_reading_a_pipe_to_its_end_is_flagged(self):
        for name in PIPE_READS:
            for pipe in PIPES:
                with self.subTest(read=name, pipe=pipe):
                    self.assertFlags(f'process.{pipe}.{name}()\n', f'reads a child\'s {pipe} to its end')
        self.assertFlags('for line in process.stdout:\n    pass\n', 'reads a child\'s stdout to its end')
        self.assertFlags('for line in process.stderr:\n    pass\n', 'reads a child\'s stderr to its end')
        self.assertFlags('process.stdin.read()\nhandle.read()\n')

    def test_a_reader_thread_may_read_its_pipe_to_the_end(self):
        reader = ('import threading\n'
                  'def drain(process):\n'
                  '    for line in process.stdout:\n'
                  '        pass\n'
                  '    process.stderr.read()\n'
                  'class Watch:\n'
                  '    def _read(self):\n'
                  '        self.process.stderr.readline()\n'
                  '        for line in self.process.stderr:\n'
                  '            pass\n'
                  '    def start(self):\n'
                  '        threading.Thread(target=self._read, daemon=True).start()\n'
                  'threading.Thread(target=drain, args=(process,)).start()\n')
        self.assertFlags(reader)
        # The same reads in a function nobody runs as a thread are flagged, and the exemption
        # covers pipe reads only: a reader thread's own unbounded wait is still flagged.
        self.assertFlags(reader.replace('target=drain', 'target=print'),
                         'reads a child\'s stdout to its end', 'reads a child\'s stderr to its end')
        self.assertFlags('import threading\n'
                         'def drain(process):\n'
                         '    process.wait()\n'
                         'threading.Thread(target=drain).start()\n', '.wait() without a timeout')


if __name__ == '__main__':
    unittest.main()
