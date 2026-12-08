"""New Mexico Secretary of State CFIS (`nm_cfis`) StateAdapter package."""

from adapters.nm_cfis.adapter import NmCfisAdapter
from adapters.nm_cfis.client import NmCfisHttpClient
from adapters.nm_cfis.parser import NM_SOURCE_SYSTEM

__all__ = [
    "NM_SOURCE_SYSTEM",
    "NmCfisAdapter",
    "NmCfisHttpClient",
]
