"""Polite rate-limited HTTP client with disk caching for the shared civic ethics disclosure API."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from odp.config import get_settings

ETHICS_PORTAL_MIN_INTERVAL_SECONDS = 0.52  # Strictly <= 2 req/s


class EthicsPortalHttpClient:
    """
    Polite, retry-capable HTTP client for Angular/.NET civic ethics disclosure portals
    (GA PeachFile & AR SOS).

    Enforces:
      - Honest identifying User-Agent (`get_settings().user_agent`)
      - Strict <= 2 req/s pacing (`min_interval >= 0.52s` on live connections)
      - Exponential backoff retries on HTTP 429 and 5xx responses
      - Disk caching of paginated catalog & profile responses under `{data_dir}/{source_system}/{cycle_year}/cache/`
      - Streaming bulk CSV downloads
    """

    def __init__(
        self,
        *,
        base_url: str,
        user_agent: str | None = None,
        timeout_seconds: float = 120.0,
        min_request_interval_seconds: float = ETHICS_PORTAL_MIN_INTERVAL_SECONDS,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        # Enforce <= 2 req/s for real network requests; allow fast mock transport in unit tests
        self.min_interval = (
            float(min_request_interval_seconds)
            if transport is not None
            else max(float(min_request_interval_seconds), ETHICS_PORTAL_MIN_INTERVAL_SECONDS)
        )
        self.max_retries = max_retries
        self._last_req_ts = 0.0

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds, connect=20.0),
            "follow_redirects": True,
            "headers": {
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/csv",
                "Content-Type": "application/json",
            },
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute a POST JSON request with pacing and exponential backoff on 429/5xx."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.post(url, json=payload)
                if resp.status_code in (429, 500, 502, 503, 504):
                    retry_after = resp.headers.get("Retry-After")
                    delay = (
                        float(retry_after)
                        if retry_after and retry_after.replace(".", "", 1).isdigit()
                        else 1.5 * (2**attempt)
                    )
                    if attempt + 1 < self.max_retries:
                        time.sleep(min(delay, 30.0))
                        continue
                resp.raise_for_status()
                parsed = resp.json()
                return parsed if isinstance(parsed, dict) else {}
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return {}

    def fetch_data_download_details(self) -> list[dict[str, Any]]:
        """Query `POST /PublicFiledReportAndDownload/GetDataDownloadDetails` catalog."""
        body = self.post_json(
            "/PublicFiledReportAndDownload/GetDataDownloadDetails",
            {"pageNumber": 1, "pageSize": 20},
        )
        data = body.get("data")
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [item for item in data["items"] if isinstance(item, dict)]
        return []

    def paginate_catalog(
        self,
        path: str,
        *,
        page_size: int = 100,
        payload_extra: dict[str, Any] | None = None,
        max_pages: int | None = None,
        cache_path: Path | None = None,
        refresh_cache: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Paginate a `POST` catalog endpoint (`data.items[]`) with optional disk cache.

        When `cache_path` exists and `refresh_cache` is False (and `max_pages` is None),
        returns cached items without making network requests.
        """
        if cache_path is not None and not refresh_cache and max_pages is None and cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    return [row for row in cached if isinstance(row, dict)]
            except ValueError:
                pass

        items: list[dict[str, Any]] = []
        page = 1
        while True:
            if max_pages is not None and page > max_pages:
                break
            payload: dict[str, Any] = {"pageNumber": page, "pageSize": page_size}
            if payload_extra:
                payload.update(payload_extra)
            body = self.post_json(path, payload)
            data = body.get("data") if isinstance(body, dict) else None
            batch = data.get("items") if isinstance(data, dict) else None
            if not isinstance(batch, list) or not batch:
                break
            dict_batch = [row for row in batch if isinstance(row, dict)]
            items.extend(dict_batch)

            total_items = data.get("totalItems") if isinstance(data, dict) else None
            if total_items is None and dict_batch:
                raw_tr = dict_batch[0].get("totalRows")
                if isinstance(raw_tr, int) and raw_tr > len(dict_batch):
                    total_items = raw_tr

            if len(dict_batch) < page_size:
                break
            if isinstance(total_items, int) and total_items > 0 and len(items) >= total_items:
                break
            page += 1

        if cache_path is not None and max_pages is None and items:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = cache_path.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(items, separators=(",", ":")), encoding="utf-8")
            tmp_path.replace(cache_path)

        return items

    def stream_bulk_csv(
        self,
        path: str,
        *,
        payload: dict[str, Any],
        dest_path: Path,
    ) -> Path:
        """Stream a bulk CSV POST export directly to disk with pacing and retry/backoff."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
        url = f"{self.base_url}/{path.lstrip('/')}"
        last_exc: Exception | None = None

        for attempt in range(self.max_retries):
            self._pace()
            try:
                with self._client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers={"Accept": "text/csv, application/octet-stream"},
                    timeout=httpx.Timeout(300.0, connect=20.0),
                ) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        if attempt + 1 < self.max_retries:
                            time.sleep(2.0 * (2**attempt))
                            continue
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=131072):
                            fh.write(chunk)
                tmp_path.replace(dest_path)
                return dest_path
            except httpx.HTTPError as exc:
                last_exc = exc
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise

        if last_exc:
            raise last_exc
        return dest_path
