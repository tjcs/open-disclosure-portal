import { getJurisdiction, SUPPORTED_SOURCES } from "@/lib/jurisdictions";

export function SearchBar({
  initialQuery = "",
  initialSource = "",
  action = "/",
}: {
  initialQuery?: string;
  initialSource?: string;
  action?: string;
}) {
  return (
    <form action={action} method="GET" className="search-form" role="search">
      <div className="field-group">
        <label htmlFor="global-search-input">
          Search committees, candidates, filings, or allowlisted participants
          (city/state/ZIP only)
        </label>
        <input
          id="global-search-input"
          name="q"
          type="search"
          className="input"
          defaultValue={initialQuery}
          placeholder="e.g., Boston, Austin, Denver, Chicago, Atlanta, candidate, or filing ID"
          autoComplete="off"
        />
      </div>
      <div className="field-group" style={{ flex: "0 1 260px" }}>
        <label htmlFor="global-source-select">Jurisdiction</label>
        <select
          id="global-source-select"
          name="source"
          className="select"
          defaultValue={initialSource}
        >
          <option value="">All States ({SUPPORTED_SOURCES.length})</option>
          {SUPPORTED_SOURCES.map((src) => {
            const j = getJurisdiction(src);
            return (
              <option key={src} value={src}>
                {j.stateName} ({j.agencyShort})
              </option>
            );
          })}
        </select>
      </div>
      <button type="submit" className="btn btn-primary">
        Search Records
      </button>
    </form>
  );
}
