export interface JurisdictionMeta {
  sourceSystem: string;
  stateCode: string;
  stateName: string;
  agencyShort: string;
  agencyFull: string;
  filerIdPrefix: string;
  officialHomeUrl: string;
  profileLinkLabel: string;
  filingLinkLabel: string;
}

export const JURISDICTIONS: Record<string, JurisdictionMeta> = {
  ma_ocpf: {
    sourceSystem: "ma_ocpf",
    stateCode: "MA",
    stateName: "Massachusetts",
    agencyShort: "OCPF",
    agencyFull: "Massachusetts Office of Campaign and Political Finance",
    filerIdPrefix: "CPF #",
    officialHomeUrl: "https://www.ocpf.us",
    profileLinkLabel: "OCPF Profile",
    filingLinkLabel: "Official OCPF Filing",
  },
  tx_tec: {
    sourceSystem: "tx_tec",
    stateCode: "TX",
    stateName: "Texas",
    agencyShort: "TEC",
    agencyFull: "Texas Ethics Commission",
    filerIdPrefix: "TEC Filer #",
    officialHomeUrl: "https://www.ethics.texas.gov/data-reports/campaign-finance/search/",
    profileLinkLabel: "TEC Search",
    filingLinkLabel: "Official TEC Portal",
  },
  wa_pdc: {
    sourceSystem: "wa_pdc",
    stateCode: "WA",
    stateName: "Washington",
    agencyShort: "PDC",
    agencyFull: "Washington Public Disclosure Commission",
    filerIdPrefix: "PDC Committee #",
    officialHomeUrl: "https://www.pdc.wa.gov/political-disclosure-reporting-data/browse-search-data",
    profileLinkLabel: "PDC Profile",
    filingLinkLabel: "Official PDC Filing",
  },
  ca_calaccess: {
    sourceSystem: "ca_calaccess",
    stateCode: "CA",
    stateName: "California",
    agencyShort: "CAL-ACCESS",
    agencyFull: "California Secretary of State (CAL-ACCESS)",
    filerIdPrefix: "CA Filer #",
    officialHomeUrl: "https://cal-access.sos.ca.gov/Campaign/",
    profileLinkLabel: "CAL-ACCESS Profile",
    filingLinkLabel: "Official CAL-ACCESS Filing",
  },
  ny_nysboe: {
    sourceSystem: "ny_nysboe",
    stateCode: "NY",
    stateName: "New York",
    agencyShort: "NYSBOE",
    agencyFull: "New York State Board of Elections (Open Data)",
    filerIdPrefix: "NY Filer #",
    officialHomeUrl: "https://publicreporting.elections.ny.gov/CandidateCommitteeDisclosure/CandidateCommitteeDisclosure",
    profileLinkLabel: "NYSBOE Dataset",
    filingLinkLabel: "Official NYSBOE Portal",
  },
};

export const SUPPORTED_SOURCES = [
  "ma_ocpf",
  "tx_tec",
  "wa_pdc",
  "ca_calaccess",
  "ny_nysboe",
] as const;

export function normalizeSourceParam(raw?: string | null): string {
  const cleaned = (raw ?? "").trim().toLowerCase();
  if (cleaned === "ma_ocpf" || cleaned === "ma") return "ma_ocpf";
  if (cleaned === "tx_tec" || cleaned === "tx") return "tx_tec";
  if (cleaned === "wa_pdc" || cleaned === "wa") return "wa_pdc";
  if (cleaned === "ca_calaccess" || cleaned === "ca") return "ca_calaccess";
  if (cleaned === "ny_nysboe" || cleaned === "ny") return "ny_nysboe";
  return "";
}

export function getJurisdiction(sourceSystem?: string | null): JurisdictionMeta {
  const key = (sourceSystem ?? "").trim().toLowerCase();
  if (key in JURISDICTIONS) {
    return JURISDICTIONS[key];
  }
  const upper = key ? key.toUpperCase() : "STATE";
  return {
    sourceSystem: key || "unknown",
    stateCode: upper.slice(0, 2),
    stateName: upper,
    agencyShort: upper,
    agencyFull: upper,
    filerIdPrefix: "Filer #",
    officialHomeUrl: "",
    profileLinkLabel: "Agency Record",
    filingLinkLabel: "Official Filing",
  };
}
