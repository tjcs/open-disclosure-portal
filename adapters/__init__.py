"""Jurisdiction adapter registry and canonical StateAdapter exports."""

from __future__ import annotations

from importlib import import_module
from typing import Callable

from adapters.base import (
    BulkArchiveSpec,
    BulkManifest,
    CommitteeDTO,
    CoverageExclusion,
    DownloadedArchive,
    ExpectedFilingRule,
    LogicalReportDTO,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    ReportedLineDTO,
    ReportVersionDTO,
    SchemaValidationResult,
    StateAdapter,
)

AdapterFactory = Callable[..., StateAdapter]

_ADAPTER_REGISTRY: dict[str, AdapterFactory] = {}
_BUILTIN_MODULE_MAP: dict[str, tuple[str, str]] = {
    "ma_ocpf": ("adapters.ma_ocpf", "MaOcpfAdapter"),
    "tx_tec": ("adapters.tx_tec", "TxTecAdapter"),
    "wa_pdc": ("adapters.wa_pdc", "WaPdcAdapter"),
    "ca_calaccess": ("adapters.ca_calaccess", "CaCalAccessAdapter"),
    "ny_nysboe": ("adapters.ny_nysboe", "NyNysboeAdapter"),
    "co_tracer": ("adapters.co_tracer", "CoTracerAdapter"),
    "pa_dos": ("adapters.pa_dos", "PaDosAdapter"),
    "il_isbe": ("adapters.il_isbe", "IlIsbeAdapter"),
    "ga_peachfile": ("adapters.ga_peachfile", "GaPeachfileAdapter"),
    "ar_sos": ("adapters.ar_sos", "ArSosAdapter"),
    "nm_cfis": ("adapters.nm_cfis", "NmCfisAdapter"),
    "ct_seec": ("adapters.ct_seec", "CtSeecAdapter"),
    "id_sos": ("adapters.id_sos", "IdSosAdapter"),
    "in_ied": ("adapters.in_ied", "InIedAdapter"),
    "or_orestar": ("adapters.or_orestar", "OrOrestarAdapter"),
    "hi_csc": ("adapters.hi_csc", "HiCscAdapter"),
    "nd_sos": ("adapters.nd_sos", "NdSosAdapter"),
    "sc_ethics": ("adapters.sc_ethics", "ScEthicsAdapter"),
    "ok_guardian": ("adapters.ok_guardian", "OkGuardianAdapter"),
    "ne_nadc": ("adapters.ne_nadc", "NeNadcAdapter"),
    "wi_ethics": ("adapters.wi_ethics", "WiEthicsAdapter"),
    "ia_iecdb": ("adapters.ia_iecdb", "IaIecdbAdapter"),
    "al_fcpa": ("adapters.al_fcpa", "AlFcpaAdapter"),
    "la_ethics": ("adapters.la_ethics", "LaEthicsAdapter"),
    "ky_kref": ("adapters.ky_kref", "KyKrefAdapter"),
}


def register_adapter(source_system: str, factory: AdapterFactory) -> None:
    """Register a StateAdapter factory under its canonical source_system key."""
    _ADAPTER_REGISTRY[source_system] = factory


def get_adapter(source_system: str, **kwargs: object) -> StateAdapter:
    """Instantiate a registered StateAdapter by source_system (lazy-loading built-ins)."""
    if source_system in _ADAPTER_REGISTRY:
        return _ADAPTER_REGISTRY[source_system](**kwargs)

    if source_system in _BUILTIN_MODULE_MAP:
        module_path, attr_name = _BUILTIN_MODULE_MAP[source_system]
        try:
            module = import_module(module_path)
        except ModuleNotFoundError as exc:
            raise KeyError(
                f"Adapter module '{module_path}' for '{source_system}' is not installed yet."
            ) from exc
        factory = getattr(module, attr_name)
        register_adapter(source_system, factory)
        return factory(**kwargs)

    raise KeyError(f"No StateAdapter registered for source_system='{source_system}'.")


def list_adapters() -> list[str]:
    """Return known registered adapter source_system identifiers."""
    return sorted(set(_ADAPTER_REGISTRY.keys()) | set(_BUILTIN_MODULE_MAP.keys()))


__all__ = [
    "AdapterFactory",
    "BulkArchiveSpec",
    "BulkManifest",
    "CommitteeDTO",
    "CoverageExclusion",
    "DownloadedArchive",
    "ExpectedFilingRule",
    "LogicalReportDTO",
    "ParsedBatch",
    "ParsedReportBundle",
    "RecentFilingStub",
    "ReportedLineDTO",
    "ReportVersionDTO",
    "SchemaValidationResult",
    "StateAdapter",
    "get_adapter",
    "list_adapters",
    "register_adapter",
]
