"""Move a stopped synthetic installation to its allocated project and listeners."""
import ipaddress
from pathlib import Path
import sys

from chronicle_ops.envfile import read_env, set_env_values, value
from chronicle_ops.receipts import write_text
from chronicle_ops.release import set_current_owner

bundle, project, http, internal, grafana, edge, core, fluent = sys.argv[1:]
path = Path(bundle) / '.env'
settings = read_env(path)
old_gateway = str(ipaddress.ip_network(value(settings, 'CHRONICLE_SUBNET')).network_address + 1)
gateway = str(ipaddress.ip_network(edge).network_address + 1)
changes = dict(COMPOSE_PROJECT_NAME=project, HTTP_PORT=http, INTERNAL_PORT=internal, GRAFANA_PORT=grafana,
               CHRONICLE_SUBNET=edge, CHRONICLE_CORE_PREFIX=core, FLUENT_BIT_FORWARD_PORT=fluent,
               CHRONICLE_STATE_DIR='.')
for key in ('CADDY_TRUSTED_PROXIES', 'POOL_ALLOWED_IPS', 'DASHBOARD_ALLOWED_IPS'):
    changes[key] = value(settings, key).replace(old_gateway + '/32', gateway + '/32')
for key in ('DASHBOARD_BASE_URL', 'DASHBOARD_ORIGINS'):
    changes[key] = value(settings, key).replace(':' + value(settings, 'INTERNAL_PORT'), ':' + internal)
write_text(path, set_env_values(path.read_text(), changes, require_existing=False))
set_current_owner(bundle, bundle)
