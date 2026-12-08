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
  co_tracer: {
    sourceSystem: "co_tracer",
    stateCode: "CO",
    stateName: "Colorado",
    agencyShort: "TRACER",
    agencyFull: "Colorado Secretary of State (TRACER)",
    filerIdPrefix: "CO ID #",
    officialHomeUrl: "https://tracer.sos.colorado.gov/PublicSite/SearchPages/CommitteeSearch.aspx",
    profileLinkLabel: "TRACER Profile",
    filingLinkLabel: "Official TRACER Portal",
  },
  pa_dos: {
    sourceSystem: "pa_dos",
    stateCode: "PA",
    stateName: "Pennsylvania",
    agencyShort: "PA DOS",
    agencyFull: "Pennsylvania Department of State",
    filerIdPrefix: "PA Filer #",
    officialHomeUrl: "https://www.pa.gov/agencies/dos/resources/voting-and-elections-resources/campaign-finance-data",
    profileLinkLabel: "PA DOS Data",
    filingLinkLabel: "Official PA DOS Data",
  },
  il_isbe: {
    sourceSystem: "il_isbe",
    stateCode: "IL",
    stateName: "Illinois",
    agencyShort: "ISBE",
    agencyFull: "Illinois State Board of Elections",
    filerIdPrefix: "IL Committee #",
    officialHomeUrl: "https://www.elections.il.gov/CampaignDisclosure/DownloadCDDataFiles.aspx",
    profileLinkLabel: "ISBE Profile",
    filingLinkLabel: "Official ISBE Filing",
  },
  ga_peachfile: {
    sourceSystem: "ga_peachfile",
    stateCode: "GA",
    stateName: "Georgia",
    agencyShort: "PeachFile",
    agencyFull: "Georgia Ethics Commission (PeachFile)",
    filerIdPrefix: "GA Filer #",
    officialHomeUrl: "https://peachfile.ethics.ga.gov/",
    profileLinkLabel: "PeachFile Portal",
    filingLinkLabel: "Official PeachFile Portal",
  },
  ar_sos: {
    sourceSystem: "ar_sos",
    stateCode: "AR",
    stateName: "Arkansas",
    agencyShort: "AR SOS",
    agencyFull: "Arkansas Secretary of State",
    filerIdPrefix: "AR Filer #",
    officialHomeUrl: "https://ethics-disclosures.sos.arkansas.gov/",
    profileLinkLabel: "AR SOS Portal",
    filingLinkLabel: "Official AR SOS Portal",
  },
  nm_cfis: {
    sourceSystem: "nm_cfis",
    stateCode: "NM",
    stateName: "New Mexico",
    agencyShort: "CFIS",
    agencyFull: "New Mexico Secretary of State (CFIS)",
    filerIdPrefix: "NM OrgID #",
    officialHomeUrl: "https://login.cfis.sos.state.nm.us/",
    profileLinkLabel: "NM CFIS Portal",
    filingLinkLabel: "Official NM CFIS Portal",
  },
  ct_seec: {
    sourceSystem: "ct_seec",
    stateCode: "CT",
    stateName: "Connecticut",
    agencyShort: "SEEC",
    agencyFull: "Connecticut State Elections Enforcement Commission (eCRIS)",
    filerIdPrefix: "CT Committee #",
    officialHomeUrl: "https://seec.ct.gov/Portal/eCRIS/CurPreYears",
    profileLinkLabel: "CT SEEC eCRIS",
    filingLinkLabel: "Official CT eCRIS Data",
  },
  id_sos: {
    sourceSystem: "id_sos",
    stateCode: "ID",
    stateName: "Idaho",
    agencyShort: "ID SOS",
    agencyFull: "Idaho Secretary of State (Sunshine)",
    filerIdPrefix: "ID Filer #",
    officialHomeUrl: "https://sunshine.voteidaho.gov/",
    profileLinkLabel: "Idaho Sunshine Portal",
    filingLinkLabel: "Official Idaho Sunshine Portal",
  },
  in_ied: {
    sourceSystem: "in_ied",
    stateCode: "IN",
    stateName: "Indiana",
    agencyShort: "IN IED",
    agencyFull: "Indiana Election Division",
    filerIdPrefix: "IN File #",
    officialHomeUrl: "https://campaignfinance.in.gov/PublicSite/Reporting/DataDownload.aspx",
    profileLinkLabel: "IN Campaign Finance Profile",
    filingLinkLabel: "Official Indiana IED Portal",
  },
  or_orestar: {
    sourceSystem: "or_orestar",
    stateCode: "OR",
    stateName: "Oregon",
    agencyShort: "ORESTAR",
    agencyFull: "Oregon Secretary of State (ORESTAR)",
    filerIdPrefix: "OR Filer #",
    officialHomeUrl: "https://secure.sos.state.or.us/orestar/gotoPublicTransactionSearch.do",
    profileLinkLabel: "ORESTAR Account",
    filingLinkLabel: "Official ORESTAR Search",
  },
  hi_csc: {
    sourceSystem: "hi_csc",
    stateCode: "HI",
    stateName: "Hawaii",
    agencyShort: "CSC",
    agencyFull: "Hawaii Campaign Spending Commission (Open Data)",
    filerIdPrefix: "HI Reg #",
    officialHomeUrl: "https://hicscdata.hawaii.gov",
    profileLinkLabel: "HI CSC Dataset",
    filingLinkLabel: "Official HI CSC Data",
  },
  nd_sos: {
    sourceSystem: "nd_sos",
    stateCode: "ND",
    stateName: "North Dakota",
    agencyShort: "ND SOS",
    agencyFull: "North Dakota Secretary of State (CFRS)",
    filerIdPrefix: "ND Registrant #",
    officialHomeUrl: "https://cfrs.sos.nd.gov/public/accessreports?tab=datadownload",
    profileLinkLabel: "ND CFRS Profile",
    filingLinkLabel: "Official ND CFRS PDF",
  },
  sc_ethics: {
    sourceSystem: "sc_ethics",
    stateCode: "SC",
    stateName: "South Carolina",
    agencyShort: "SC Ethics",
    agencyFull: "South Carolina State Ethics Commission",
    filerIdPrefix: "SC Campaign #",
    officialHomeUrl: "https://ethicsfiling.sc.gov/public/campaign-reports/reports",
    profileLinkLabel: "SC Ethics Profile",
    filingLinkLabel: "Official SC Ethics Report",
  },
};

export const SUPPORTED_SOURCES = [
  "ma_ocpf",
  "tx_tec",
  "wa_pdc",
  "ca_calaccess",
  "ny_nysboe",
  "co_tracer",
  "pa_dos",
  "il_isbe",
  "ga_peachfile",
  "ar_sos",
  "nm_cfis",
  "ct_seec",
  "id_sos",
  "in_ied",
  "or_orestar",
  "hi_csc",
  "nd_sos",
  "sc_ethics",
] as const;

export function normalizeSourceParam(raw?: string | null): string {
  const cleaned = (raw ?? "").trim().toLowerCase();
  if (!cleaned) return "";
  for (const src of SUPPORTED_SOURCES) {
    const meta = JURISDICTIONS[src];
    if (cleaned === src || cleaned === meta.stateCode.toLowerCase()) {
      return src;
    }
  }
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
