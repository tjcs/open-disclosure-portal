"""Texas Ethics Commission (TEC) StateAdapter package (`tx_tec`)."""

from adapters.tx_tec.adapter import TxTecAdapter
from adapters.tx_tec.parser import TX_SOURCE_SYSTEM

__all__ = ["TX_SOURCE_SYSTEM", "TxTecAdapter"]
