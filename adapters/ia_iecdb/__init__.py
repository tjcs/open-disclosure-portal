"""Iowa Ethics and Campaign Disclosure Board (`ia_iecdb`) StateAdapter package."""

from adapters.ia_iecdb.adapter import IaIecdbAdapter
from adapters.ia_iecdb.parser import IA_SOURCE_SYSTEM

__all__ = ["IA_SOURCE_SYSTEM", "IaIecdbAdapter"]
