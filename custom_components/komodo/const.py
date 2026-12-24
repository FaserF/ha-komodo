"""Constants for the Komodo integration."""

from homeassistant.const import (
    CONF_API_KEY as CONF_API_KEY,
)
from homeassistant.const import (
    CONF_CLIENT_SECRET,
)
from homeassistant.const import (
    CONF_HOST as CONF_HOST,
)

DOMAIN = "komodo"
CONF_API_SECRET = CONF_CLIENT_SECRET
CONF_GITHUB_TOKEN = "github_token"
CONF_REGISTRY_UPDATE_CHECK = "registry_update_check"
DEFAULT_REGISTRY_UPDATE_CHECK = True
REGISTRY_CHECK_INTERVAL_SECONDS = 3600
CONTAINER_META_TTL_SECONDS = 21600
# Legacy option, replaced by the per-category options below
CONF_CONTAINER_ENTITIES = "container_entities"
CONF_CONTAINER_CPU = "container_cpu"
CONF_CONTAINER_MEMORY = "container_memory"
CONF_CONTAINER_NETWORK = "container_network"
CONF_CONTAINER_DISK = "container_disk"
CONTAINER_CATEGORIES = (
    CONF_CONTAINER_CPU,
    CONF_CONTAINER_MEMORY,
    CONF_CONTAINER_NETWORK,
    CONF_CONTAINER_DISK,
)


def enabled_container_categories(options) -> frozenset[str]:
    """Return the container sensor categories enabled in the entry options.

    Entries created before the per-category options only have the legacy
    CONF_CONTAINER_ENTITIES flag, which applies to all categories.
    """
    legacy = options.get(CONF_CONTAINER_ENTITIES, False)
    return frozenset(c for c in CONTAINER_CATEGORIES if options.get(c, legacy))
