"""Writes the restore drill's docker-compose.traefik.yml / docker-compose.production.yml.

Input: `docker compose -f docker/docker-compose.traefik.yml -f docker/docker-compose.production.yml
config --no-interpolate --format json` of the checkout, so every ${VAR} (POSTGRES_DB, POSTGRES_USER,
BACKEND_IMAGE@sha256:BACKEND_DIGEST, ...) is still resolved by Compose from the env file at run time,
as on a real deployment.

Kept: every service the shipped stack starts without a profile (the full stack restore-chronicle.sh
checks), with its image, command, healthcheck, volumes and secrets. Changed, and only so the drill
cannot touch another stack on the same Docker host:
  - bind-mount and secret sources point at the drill's copy of the checkout;
  - every network name carries the drill's prefix, and the external `traefik-apps` network is the
    drill's own;
  - every network gets an explicit /27 of the free subnet the drill selected (selfhost/network-subnet.py;
    a private range pg_hba-ssl.conf admits over TLS), chronicle-internal the first: Docker's predefined
    address pools are fully subnetted on the drill host ("all predefined address pools have been fully
    subnetted"), so a network left to them cannot be created;
  - Traefik publishes a free loopback port instead of 80;
  - chronicle-frontend (FRONTEND_IMAGE) and chronicle-preprocessing-frontend use the drill's stand-in
    static image (both are static nginx sites built from chronicle-web and preprocessing-web, which
    the drill does not build); it answers /health on 8080 as they do. Their healthchecks, read-only
    roots and tmpfs mounts are the shipped ones.
Left out: the sso and vault profiles, which the shipped stack does not start either.

Usage: make-stack.py <merged.json> <checkout> <drill root> <prefix> <subnet> <stand-in image>
"""

import ipaddress
import json
import sys

merged, checkout, root, prefix, subnet, standin = sys.argv[1:7]
config = json.load(open(merged))


def moved(path):
    if isinstance(path, str) and (path == checkout or path.startswith(checkout + "/")):
        return root + path[len(checkout) :]
    return path


services = {}
networks, volumes, secrets = set(), set(), set()
for name, service in config["services"].items():
    if service.get("profiles"):
        continue
    for volume in service.get("volumes", []):
        if volume.get("target") == "/usr/share/nginx/html":
            # ${PREPROCESSING_WEB_DIST:-../preprocessing-web/dist}: the drill's empty site folder.
            volume.update({"type": "bind", "source": f"{root}/preprocessing-web/dist"})
            volume.pop("volume", None)
        elif volume.get("type") == "bind":
            volume["source"] = moved(volume["source"])
        elif volume.get("type") == "volume":
            volumes.add(volume["source"])
    networks.update((service.get("networks") or {}).keys())
    for secret in service.get("secrets", []):
        secrets.add(secret["source"] if isinstance(secret, dict) else secret)
    if service.get("depends_on"):
        service["depends_on"] = {
            dep: cond for dep, cond in service["depends_on"].items() if not config["services"][dep].get("profiles")
        }
    services[name] = service

services["traefik"]["ports"] = [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8080, "protocol": "tcp"}]
services["chronicle-preprocessing-frontend"]["image"] = standin

out_networks = {}
ordered = sorted(networks, key=lambda name: (name != "chronicle-internal", name))
pieces = list(ipaddress.ip_network(subnet).subnets(new_prefix=27))
if len(pieces) < len(ordered):
    sys.exit(f"{subnet} has {len(pieces)} /27 subnets for {len(ordered)} networks")
for name, piece in zip(ordered, pieces):
    network = {k: v for k, v in config["networks"][name].items() if k not in ("external", "ipam")}
    network["name"] = f"{prefix}-{name}"
    network["ipam"] = {"config": [{"subnet": str(piece)}]}
    out_networks[name] = network

out = {
    "name": config["name"],
    "services": services,
    "networks": out_networks,
    # `config` writes each volume's name for the project it rendered ("chronicle_<volume>"); the
    # source file names none, so Compose scopes them to the project in use. Keep it that way.
    "volumes": {name: {k: v for k, v in config["volumes"][name].items() if k != "name"} for name in sorted(volumes)},
    "secrets": {name: {"file": moved(config["secrets"][name]["file"])} for name in sorted(secrets)},
}
json.dump(out, open(f"{root}/docker/docker-compose.traefik.yml", "w"), indent=1)
json.dump({"services": {}}, open(f"{root}/docker/docker-compose.production.yml", "w"))
print("drill stack:", ", ".join(sorted(services)))
