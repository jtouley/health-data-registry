"""health-data-registry: a read-only MCP server over reviewed public health dataset contracts."""

from typing import IO, Any

import yaml

__version__ = "0.0.1"

# Reading YAML: what yaml.safe_load returns, parsed by libyaml's C parser where PyYAML was built with it.
# SafeLoader and CSafeLoader share the same constructor (SafeConstructor) and resolver; only the parser differs, so
# they build the same Python objects from the same text and raise yaml.YAMLError on the same bad input (the wording
# of the message differs). The pure-Python parser was most of the time spent loading the registry and generating
# transform/, in the server and in the offline tests. PyYAML's wheels ship libyaml; a build without it falls back to
# the pure-Python parser. Here rather than in a module of its own: a new module is a new mutation shard.
YAML_LOADER: type[yaml.SafeLoader] | type[yaml.CSafeLoader] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_yaml(stream: str | bytes | IO[str] | IO[bytes]) -> Any:
    """What yaml.safe_load(stream) returns: yaml.load's own body, with the safe loader fixed."""
    loader = YAML_LOADER(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()
