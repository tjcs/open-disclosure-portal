"use client";

import { useState, useTransition } from "react";
import { useRouter } from "next/navigation";

export function WatchlistButton({
  committeeNsId,
  committeeName,
  initialWatched,
}: {
  committeeNsId: string;
  committeeName: string;
  initialWatched: boolean;
}) {
  const router = useRouter();
  const [watched, setWatched] = useState(initialWatched);
  const [error, setError] = useState<string | null>(null);
  const [isPending, startTransition] = useTransition();

  async function handleToggle() {
    setError(null);
    const nextWatched = !watched;
    try {
      const res = await fetch("/api/watchlist", {
        method: nextWatched ? "POST" : "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ committee_ns_id: committeeNsId }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.error || `Request failed (${res.status})`);
      }
      setWatched(nextWatched);
      startTransition(() => {
        router.refresh();
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Watchlist update failed");
    }
  }

  return (
    <div className="actions-row">
      <button
        type="button"
        className="btn btn-secondary"
        aria-pressed={watched}
        aria-label={
          watched
            ? `Remove ${committeeName} from newsroom watchlist`
            : `Add ${committeeName} to newsroom watchlist`
        }
        disabled={isPending}
        onClick={handleToggle}
      >
        {watched ? "Watching Committee (Remove)" : "Watch Committee"}
      </button>
      {error && (
        <span className="small" role="alert" style={{ color: "#991b1b" }}>
          {error}
        </span>
      )}
    </div>
  );
}
