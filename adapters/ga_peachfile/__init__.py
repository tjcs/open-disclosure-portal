"""Georgia Government Transparency and Campaign Finance Commission (PeachFile) StateAdapter."""

from adapters.ga_peachfile.adapter import GaPeachfileAdapter
from adapters.ga_peachfile.parser import GA_SOURCE_SYSTEM

__all__ = ["GA_SOURCE_SYSTEM", "GaPeachfileAdapter"]
