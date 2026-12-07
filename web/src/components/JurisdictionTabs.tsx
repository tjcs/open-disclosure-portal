import Link from "next/link";

const OPTIONS = [
  { value: "", label: "All States" },
  { value: "ma_ocpf", label: "Massachusetts (OCPF)" },
  { value: "tx_tec", label: "Texas (TEC)" },
  { value: "wa_pdc", label: "Washington (PDC)" },
  { value: "ca_calaccess", label: "California (CAL-ACCESS)" },
  { value: "ny_nysboe", label: "New York (NYSBOE)" },
] as const;

export function JurisdictionTabs({
  basePath,
  selectedSource,
  extraParams = {},
}: {
  basePath: string;
  selectedSource: string;
  extraParams?: Record<string, string>;
}) {
  return (
    <nav
      aria-label="Jurisdiction filter"
      style={{
        display: "flex",
        flexWrap: "wrap",
        gap: "0.5rem",
        marginBottom: "1rem",
      }}
    >
      {OPTIONS.map((opt) => {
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
            className={active ? "btn btn-primary" : "btn btn-secondary"}
            style={{ minHeight: "36px", padding: "0.35rem 0.75rem", fontSize: "0.875rem" }}
          >
            {opt.label}
          </Link>
        );
      })}
    </nav>
  );
}
