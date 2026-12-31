"""Priority-tiered MCP stdio standby and idle-sleep proxy."""

from ._version import VERSION as __version__
from .proxy import (
    DEFAULT_CONFIG_ENV,
    DEFAULT_HOME_ENV,
    DEFAULT_IDLE_SECONDS,
    DISCOVERY_METHODS,
    StandbyProxy,
    default_config_path,
    default_home_dir,
    encode_message,
    load_config,
    main,
    print_status,
    read_framed_message,
)

__all__ = [
    "DEFAULT_CONFIG_ENV",
    "DEFAULT_HOME_ENV",
    "DEFAULT_IDLE_SECONDS",
    "DISCOVERY_METHODS",
    "StandbyProxy",
    "__version__",
    "default_config_path",
    "default_home_dir",
    "encode_message",
    "load_config",
    "main",
    "print_status",
    "read_framed_message",
]
