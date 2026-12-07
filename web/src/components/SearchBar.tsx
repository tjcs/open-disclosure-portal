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
          placeholder="e.g., Boston, Austin, Seattle, Sacramento, Albany, candidate, or filing ID"
          autoComplete="off"
        />
      </div>
      <div className="field-group" style={{ flex: "0 1 240px" }}>
        <label htmlFor="global-source-select">Jurisdiction</label>
        <select
          id="global-source-select"
          name="source"
          className="select"
          defaultValue={initialSource}
        >
          <option value="">All States (MA, TX, WA, CA, NY)</option>
          <option value="ma_ocpf">Massachusetts (OCPF)</option>
          <option value="tx_tec">Texas (TEC)</option>
          <option value="wa_pdc">Washington (PDC)</option>
          <option value="ca_calaccess">California (CAL-ACCESS)</option>
          <option value="ny_nysboe">New York (NYSBOE)</option>
        </select>
      </div>
      <button type="submit" className="btn btn-primary">
        Search Records
      </button>
    </form>
  );
}
