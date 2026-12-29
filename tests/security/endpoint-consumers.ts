// Extract executable requests, following imported builders and forwarding wrappers.
import { resolve } from 'node:path';
import {
  API, type Project, Symbol as CompilerSymbol, SymbolFlags,
} from '../../chronicle-web/node_modules/typescript/dist/api/async/api.js';
import { createFileSystemLayer } from '../../chronicle-web/node_modules/typescript/dist/api/fs.js';
import * as ts from '../../chronicle-web/node_modules/typescript/dist/ast/index.js';

const filenames = Bun.argv.slice(2).map((name) => resolve(name));
const web = resolve(import.meta.dir, '../../chronicle-web');
const configPath = resolve(web, 'tsconfig.endpoint-consumers.json');
const config = JSON.stringify({
  files: filenames,
  compilerOptions: {
    target: 'esnext',
    module: 'esnext',
    moduleResolution: 'bundler',
    jsx: 'preserve',
    paths: { '@/*': ['./src/modern/*'] },
    skipLibCheck: true,
    types: [],
  },
});
const api = new API({ cwd: web });

async function extract(project: Project) {
  const { checker, program } = project;
  const files = await Promise.all(filenames.map(async (name) => {
    const file = await program.getSourceFile(name);
    if (!file) throw new Error(`Cannot read executable request source: ${name}`);
    return file;
  }));
  const calls: ts.CallExpression[] = [];
  const requests: { method: string; path: string; callee: string }[] = [];
  const failures = new Set<string>();
  const declarations = new Map<ts.Identifier | CompilerSymbol, Promise<ts.Node | undefined>>();
  const callees = new Map<ts.Identifier, CompilerSymbol | undefined>();
  type Bindings = Map<ts.Node, ts.Node>;
  type Callable = ts.FunctionDeclaration | ts.ArrowFunction | ts.FunctionExpression;
  function isCallable(node: ts.Node): node is Callable {
    return ts.isFunctionDeclaration(node) || ts.isArrowFunction(node) || ts.isFunctionExpression(node);
  }
  async function resolveDeclaration(node: ts.Identifier | CompilerSymbol): Promise<ts.Node | undefined> {
    let symbol = node instanceof CompilerSymbol ? node : await checker.getSymbolAtLocation(node);
    if (symbol && symbol.flags & SymbolFlags.Alias) symbol = await checker.getAliasedSymbol(symbol);
    return (symbol?.valueDeclaration ?? symbol?.declarations[0])?.resolve();
  }
  function declaration(node: ts.Node) {
    if (!ts.isIdentifier(node)) return undefined;
    const key = callees.has(node) ? callees.get(node) : node;
    if (!key) return undefined;
    let result = declarations.get(key);
    if (!result) {
      result = resolveDeclaration(key);
      declarations.set(key, result);
    }
    return result;
  }
  async function unwrap(node: ts.Node | undefined, bindings: Bindings, seen = new Set<ts.Node>()): Promise<ts.Node | undefined> {
    if (!node || seen.has(node)) return node;
    seen.add(node);
    if (ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isSatisfiesExpression(node))
      return unwrap(node.expression, bindings, seen);
    if (ts.isIdentifier(node)) {
      const target = await declaration(node);
      if (target && bindings.has(target)) return unwrap(bindings.get(target), bindings, seen);
      if (target && ts.isVariableDeclaration(target)) return unwrap(target.initializer, bindings, seen);
      if (target && ts.isFunctionDeclaration(target)) return target;
    }
    return node;
  }
  async function values(node: ts.Node | undefined, bindings: Bindings, seen = new Set<ts.Node>()): Promise<string[]> {
    node = await unwrap(node, bindings);
    if (!node || seen.has(node)) return [];
    seen = new Set(seen).add(node);
    if (ts.isStringLiteralLikeNode(node)) return [node.text];
    if (ts.isTemplateExpression(node)) return templateValues(node, bindings, seen);
    if (ts.isConditionalExpression(node))
      return [...await values(node.whenTrue, bindings, seen), ...await values(node.whenFalse, bindings, seen)];
    if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.PlusToken) {
      return concatenatedValues(node, bindings, seen);
    }
    if (ts.isCallExpression(node)) {
      return callValues(node, bindings, seen);
    }
    if (isCallable(node)) return returnValues(node, bindings, seen);
    return [];
  }
  async function templateValues(node: ts.TemplateExpression, bindings: Bindings, seen: Set<ts.Node>) {
    let paths = [node.head.text];
    for (const span of node.templateSpans) {
      const alternatives = await values(span.expression, bindings, seen);
      paths = paths.flatMap((path) =>
        (alternatives.length ? alternatives : ['{}']).map((part) => path + part + span.literal.text),
      );
    }
    return paths;
  }
  async function concatenatedValues(node: ts.BinaryExpression, bindings: Bindings, seen: Set<ts.Node>) {
    const left = await values(node.left, bindings, seen);
    const right = await values(node.right, bindings, seen);
    if (!left.length && !right.length) return [];
    return (left.length ? left : ['{}']).flatMap((a) => (right.length ? right : ['{}']).map((b) => a + b));
  }
  function bindArguments(
    target: ts.FunctionLikeDeclaration,
    call: ts.CallExpression,
    bindings: Bindings,
  ): Bindings {
    const bound = new Map(bindings);
    target.parameters.forEach((parameter, index) => {
      if (call.arguments[index]) bound.set(parameter, call.arguments[index]);
    });
    return bound;
  }
  async function callValues(node: ts.CallExpression, bindings: Bindings, seen: Set<ts.Node>) {
    if (ts.isIdentifier(node.expression) && node.expression.text === 'encodeURIComponent')
      return values(node.arguments[0], bindings, seen);
    const target = await unwrap(node.expression, bindings);
    if (!target || !isCallable(target)) return [];
    return values(target, bindArguments(target, node, bindings), seen);
  }
  async function returnValues(node: Callable, bindings: Bindings, seen: Set<ts.Node>) {
    if (!node.body) return [];
    if (!ts.isBlock(node.body)) return values(node.body, bindings, seen);
    const expressions: (ts.Expression | undefined)[] = [];
    function returns(member: ts.Node) {
      if (ts.isReturnStatement(member)) expressions.push(member.expression);
      else if (!ts.isFunctionLikeDeclaration(member)) member.forEachChild(returns);
    }
    node.body.forEachChild(returns);
    return (await Promise.all(expressions.map((expression) => values(expression, bindings, seen)))).flat();
  }
  async function property(node: ts.Node | undefined, name: string, bindings: Bindings): Promise<ts.Node | undefined> {
    node = await unwrap(node, bindings);
    if (!node || !ts.isObjectLiteralExpression(node)) return undefined;
    for (const item of [...node.properties].reverse()) {
      if (ts.isPropertyAssignment(item) && item.name.getText().replace(/^['"]|['"]$/g, '') === name)
        return item.initializer;
      if (ts.isShorthandPropertyAssignment(item) && ts.isIdentifier(item.name) && item.name.text === name) return item.name;
      if (ts.isSpreadAssignment(item)) {
        const found = await property(item.expression, name, bindings);
        if (found) return found;
      }
    }
    return undefined;
  }
  async function record(
    node: ts.Node | undefined,
    init?: ts.Node,
    callee = 'baseQuery',
    bindings: Bindings = new Map(),
    seen = new Set<ts.Node>(),
  ) {
    if (!node) return;
    const resolved = await unwrap(node, bindings);
    const object = resolved && ts.isObjectLiteralExpression(resolved) ? resolved : undefined;
    const url = object ? await property(object, 'url', bindings) : node;
    const paths = await values(url, bindings);
    if (
      paths.length &&
      paths.every((path) => path.startsWith('/') || path.includes('/chronicle/') || /^https?:\/\//.test(path))
    )
      return recordPaths(paths, object ?? init, bindings, callee);
    if (await forwardParameter(resolved, bindings, seen, (bound, next) => record(node, init, callee, bound, next))) return;
    failures.add(`Unresolved request: ${node.getSourceFile().fileName}: ${node.getText()}`);
  }
  async function recordPaths(paths: string[], object: ts.Node | undefined, bindings: Bindings, callee: string) {
    const method = await property(object, 'method', bindings);
    const methods = await values(method, bindings);
    if (method && !methods.length) {
      failures.add(`Unresolved request method: ${method.getSourceFile().fileName}: ${method.getText()}`);
      return;
    }
    for (const path of paths)
      for (const verb of methods.length ? methods : ['GET']) requests.push({ method: verb.toUpperCase(), path, callee });
  }
  async function forwardParameter(
    resolved: ts.Node | undefined,
    bindings: Bindings,
    seen: Set<ts.Node>,
    visit: (bound: Bindings, next: Set<ts.Node>) => Promise<void>,
  ): Promise<boolean> {
    // A parameter is resolved at every invocation of its forwarding function, never silently omitted.
    const parameter = resolved && await declaration(resolved);
    if (parameter && ts.isParameterDeclaration(parameter) && parameter.parent && !seen.has(parameter.parent)) {
      const owner = parameter.parent;
      if (!ts.isFunctionLikeDeclaration(owner)) return false;
      let found = false;
      for (const call of calls) {
        if (await unwrap(call.expression, bindings) !== owner) continue;
        found = true;
        const bound = bindArguments(owner, call, bindings);
        await visit(bound, new Set(seen).add(owner));
      }
      return found;
    }
    return false;
  }
  async function recordForwardedHelper(call: ts.CallExpression, bindings: Bindings = new Map(), seen = new Set<ts.Node>()) {
    const fetcher = await unwrap(call.arguments[0], bindings);
    if (fetcher && ts.isIdentifier(fetcher) && fetcher.text === 'baseQuery') {
      await record(call.arguments[1], undefined, 'baseQuery', bindings);
      return;
    }
    // Follow the fetcher and URL together. A helper called with a non-network function is not a consumer.
    await forwardParameter(fetcher, bindings, seen, (bound, next) => recordForwardedHelper(call, bound, next));
  }
  for (const file of files) {
    function index(node: ts.Node) {
      if (ts.isCallExpression(node)) calls.push(node);
      node.forEachChild(index);
    }
    index(file);
  }
  // Forwarding wrappers inspect every call. Resolve their identifiers in one compiler round trip.
  const names = calls.map((call) => call.expression).filter(ts.isIdentifier);
  const symbols = await checker.getSymbolAtLocation(names);
  for (const [index, name] of names.entries()) callees.set(name, symbols[index]);
  for (const call of calls) {
    const callee = call.expression.getText();
    if (/^(?:fetch|fetchWithCsrf|fetchWithActivity|baseQuery|rawBaseQuery)$/.test(callee))
      await record(call.arguments[0], call.arguments[1], callee);
    if (/^(?:readAllRows|readAllPages|readRevisionedResource)$/.test(callee)) await recordForwardedHelper(call);
    if (/\.(?:mutation|query)$/.test(callee)) {
      const query = await unwrap(await property(call.arguments[0], 'query', new Map()), new Map());
      if (query && (ts.isArrowFunction(query) || ts.isFunctionExpression(query))) {
        if (!ts.isBlock(query.body)) await record(query.body);
        else for (const item of query.body.statements.filter(ts.isReturnStatement)) await record(item.expression);
      }
    }
  }
  if (failures.size) {
    process.stderr.write(`${[...failures].join('\n')}\n`);
    process.exitCode = 1;
  } else process.stdout.write(JSON.stringify(requests));
}

try {
  const snapshot = await api.createSnapshot({
    openProjects: [configPath],
    fileSystem: createFileSystemLayer([[configPath, config]]),
  });
  try {
    const project = snapshot.getConfiguredProject(configPath);
    if (!project) throw new Error(`Cannot load the executable request project: ${configPath}`);
    await extract(project);
  } finally {
    await snapshot.dispose();
  }
} finally {
  await api.close();
}
