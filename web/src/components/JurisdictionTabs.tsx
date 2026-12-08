import Link from "next/link";
import { getJurisdiction, SUPPORTED_SOURCES } from "@/lib/jurisdictions";

export function JurisdictionTabs({
  basePath,
  selectedSource,
  extraParams = {},
}: {
  basePath: string;
  selectedSource: string;
  extraParams?: Record<string, string>;
}) {
  const options = [
    {
      value: "",
      label: `All (${SUPPORTED_SOURCES.length})`,
      fullLabel: `All ${SUPPORTED_SOURCES.length} states`,
    },
    ...SUPPORTED_SOURCES.map((src) => {
      const j = getJurisdiction(src);
      return {
        value: src,
        label: j.stateCode,
        fullLabel: `${j.stateName} (${j.agencyShort})`,
      };
    }),
  ];

  return (
    <nav aria-label="Jurisdiction filter" className="jurisdiction-tabs">
      {options.map((opt) => {
        const params = new URLSearchParams();
        for (const [k, v] of Object.entries(extraParams)) {
          if (v) params.set(k, v);
        }
        if (opt.value) params.set("source", opt.value);
        const qs = params.toString();
        const href = qs ? `${basePath}?${qs}` : basePath;
        const active = selectedSource === opt.value;
        return (
          <Link
            key={opt.value || "all"}
            href={href}
            aria-current={active ? "page" : undefined}
            aria-label={opt.fullLabel}
            title={opt.fullLabel}
            className={
              active
                ? "btn btn-primary jurisdiction-chip"
                : "btn btn-secondary jurisdiction-chip"
            }
          >
            {opt.label}
          </Link>
        );
      })}
    </nav>
  );
}
