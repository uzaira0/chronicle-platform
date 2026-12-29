"""Local, read-only explorer over the same working-tree scan as the contract checker."""

import json
from collections import defaultdict
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import time_ns
from urllib.parse import unquote, urlsplit


def query(edges, node, direction, transitive):
    """Walk each direction independently so a sibling reader cannot become an input."""
    if not node:
        return edges
    found = set()
    for key, other, way in (("from", "to", "downstream"), ("to", "from", "upstream")):
        if direction not in ("both", way):
            continue
        adjacent = defaultdict(list)
        for i, edge in enumerate(edges):
            adjacent[edge[key]].append(i)
        # Prefer the exact node. Helpers with only file-specific identities also accept their bare name.
        queue = [node] if node in adjacent else [n for n in adjacent if n.startswith(node + " [file:")]
        seen = set()
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            for i in adjacent[current]:
                found.add(i)
                edge = edges[i]
                # Two calls can select different members of one runtime family. A query
                # starting at the family still follows each consumer to its callers.
                into_family = edge.get("runtime") and edge["kind"] == ("write" if way == "downstream" else "read")
                if transitive and edge["kind"] != "unresolved" and not into_family:
                    queue.append(edge[other])
    return [edges[i] for i in sorted(found)]


def serve(root, port, scan):
    # Source links are confined to known graph inputs, never a directory listing.
    sources: set[str] = set()
    acceptance = "docs/handoff/storage-acceptance.tsv"

    class Handler(BaseHTTPRequestHandler):
        def get(self):
            path = unquote(urlsplit(self.path).path)
            if path == "/":
                return "text/html", (root / "scripts/storage-state-graph.html").read_text()
            if path == "/graph.json":
                sources.clear()
                # A link is valid only if its source predates this scan, including time spent scanning.
                started = str(time_ns())
                edges = scan()
                for edge in edges:
                    if edge.get("file") and edge.get("line"):
                        sources.add(edge["file"])
                        edge["sourceVersion"] = started
                return "application/json", json.dumps(edges, ensure_ascii=False)
            if path.startswith("/source/"):
                name = path.removeprefix("/source/")
                source = root / name
                version = urlsplit(self.path).query.removeprefix("v=")
                if name != acceptance and not (version.isdecimal() and len(version) <= 20):
                    return None
                if ((name in sources or name == acceptance) and source.is_relative_to(root)
                        and source.resolve() == source and source.is_file()):
                    try:
                        lines = source.read_text().splitlines()
                        if name == acceptance or source.stat().st_ctime_ns < int(version) <= time_ns():
                            return "text/html", '<!doctype html><style>:target{background:#ffe485}</style><pre>' + "\n".join(
                                f'<span id="L{i}">{i:5d}  {escape(line)}</span>' for i, line in enumerate(lines, 1)
                            ) + "</pre>"
                    except FileNotFoundError:
                        pass
                return "text/html", ("<!doctype html><title>Source changed</title>"
                                     "<p>Source changed or was removed. Return to the explorer and search again.</p>")
            return None

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{server.server_port}":
                self.send_error(403)
                return
            try:
                response = self.get()
            except Exception as exc:  # noqa: BLE001 - a failed request must never serve a previous scan
                self.send_error(500, "Storage graph scan failed", str(exc))
                return
            if response is None:
                self.send_error(404)
                return
            mime, content = response
            data = content.encode()
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(data)

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()
