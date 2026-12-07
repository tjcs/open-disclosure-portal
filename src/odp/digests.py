"""Neutral HTML + plain-text alert & dry-run digest generator."""

from __future__ import annotations

import hashlib
import html
from datetime import date, datetime
from typing import Any

import psycopg

from odp.config import get_settings
from odp.models import DigestPreviewItem


def format_cents(cents: int | None) -> str:
    """Format integer cents into neutral USD string (e.g. $1,234.56 or -$100.00)."""
    if cents is None:
        return "N/A"
    sign = "-" if cents < 0 else ""
    abs_cents = abs(int(cents))
    dollars = abs_cents // 100
    rem = abs_cents % 100
    return f"{sign}${dollars:,}.{rem:02d}"


def _hash_payload(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_location(city: str | None, state: str | None, zip_code: str | None = None) -> str:
    """Allowlisted location formatter (city, state, ZIP only — never street address)."""
    parts: list[str] = []
    if city and city.strip():
        parts.append(city.strip())
    if state and state.strip():
        parts.append(state.strip().upper())
    loc = ", ".join(parts)
    if zip_code and zip_code.strip():
        z = zip_code.strip()[:5]
        loc = f"{loc} {z}".strip() if loc else z
    return loc


def _corrections_url(portal_base_url: str | None = None) -> str:
    base = (portal_base_url or get_settings().portal_base_url).rstrip("/")
    return f"{base}/corrections"


def enqueue_alert(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    agency_filing_id: str,
    agency_amendment_id: str = "",
    content_hash: str,
    alert_kind: str,
    subject: str,
    body_text: str,
    body_html: str,
    committee_ns_id: str | None = None,
    version_id: str | None = None,
    status: str = "pending",
) -> int | None:
    """
    Insert a deduplicated alert into alert_outbox keyed on
    (agency_filing_id, agency_amendment_id, content_hash).
    Returns alert_id if inserted, or None if already deduplicated or suppressed.
    """
    # Check active committee/version/logical_report suppressions before queuing
    if committee_ns_id or version_id:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1
                FROM suppressions s
                WHERE s.source_system = %s
                  AND s.lifted_at IS NULL
                  AND (
                    (%s::text IS NOT NULL AND s.target_type = 'committee' AND s.target_id = %s::text)
                    OR (%s::text IS NOT NULL AND s.target_type = 'version' AND s.target_id = %s::text)
                  )
                LIMIT 1;
                """,
                (source_system, committee_ns_id, committee_ns_id, version_id, version_id),
            )
            if cur.fetchone() is not None:
                status = "suppressed"

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO alert_outbox (
              source_system, agency_filing_id, agency_amendment_id, content_hash,
              alert_kind, committee_ns_id, version_id, subject, body_text, body_html, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (agency_filing_id, agency_amendment_id, content_hash) DO NOTHING
            RETURNING alert_id;
            """,
            (
                source_system,
                agency_filing_id,
                agency_amendment_id,
                content_hash,
                alert_kind,
                committee_ns_id,
                version_id,
                subject,
                body_text,
                body_html,
                status,
            ),
        )
        row = cur.fetchone()
        return int(row["alert_id"]) if row else None


def enqueue_alerts_batch(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    alerts: list[dict[str, Any]],
) -> int:
    """
    Bulk-insert deduplicated alerts into alert_outbox in O(1) WAN round-trips
    while respecting active committee/version suppressions.
    Returns exact count of newly inserted alerts.
    """
    if not alerts:
        return 0

    suppressed_committees: set[str] = set()
    suppressed_versions: set[str] = set()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT target_type, target_id
            FROM suppressions
            WHERE source_system = %s
              AND lifted_at IS NULL
              AND target_type IN ('committee', 'version');
            """,
            (source_system,),
        )
        for srow in cur.fetchall():
            if srow["target_type"] == "committee":
                suppressed_committees.add(srow["target_id"])
            elif srow["target_type"] == "version":
                suppressed_versions.add(srow["target_id"])

        cur.execute("SELECT count(*)::BIGINT AS cnt FROM alert_outbox WHERE source_system = %s;", (source_system,))
        before_cnt = int(cur.fetchone()["cnt"])

        params: list[tuple[Any, ...]] = []
        seen_keys: set[tuple[str, str, str]] = set()
        for item in alerts:
            key = (
                str(item["agency_filing_id"]),
                str(item.get("agency_amendment_id", "")),
                str(item["content_hash"]),
            )
            if key in seen_keys:
                continue
            seen_keys.add(key)
            cid = item.get("committee_ns_id")
            vid = item.get("version_id")
            status = item.get("status", "pending")
            if (cid and cid in suppressed_committees) or (vid and vid in suppressed_versions):
                status = "suppressed"
            params.append(
                (
                    source_system,
                    key[0],
                    key[1],
                    key[2],
                    item["alert_kind"],
                    cid,
                    vid,
                    item["subject"],
                    item["body_text"],
                    item["body_html"],
                    status,
                )
            )

        # Insert in batches of 500 via psycopg3 pipelined executemany
        insert_sql = """
            INSERT INTO alert_outbox (
              source_system, agency_filing_id, agency_amendment_id, content_hash,
              alert_kind, committee_ns_id, version_id, subject, body_text, body_html, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (agency_filing_id, agency_amendment_id, content_hash) DO NOTHING;
        """
        for idx in range(0, len(params), 500):
            cur.executemany(insert_sql, params[idx : idx + 500])

        cur.execute("SELECT count(*)::BIGINT AS cnt FROM alert_outbox WHERE source_system = %s;", (source_system,))
        after_cnt = int(cur.fetchone()["cnt"])
        return max(0, after_cnt - before_cnt)


def build_filing_alert_copy(
    *,
    committee_name: str,
    agency_report_type_desc: str,
    agency_filing_id: str,
    version_status: str,
    raised_cents: int | None,
    spent_cents: int | None,
    cash_on_hand_cents: int | None,
    official_url: str,
    city: str | None = None,
    state: str | None = None,
    amendment_reason: str | None = None,
    prior_raised_cents: int | None = None,
    prior_spent_cents: int | None = None,
    portal_base_url: str | None = None,
) -> tuple[str, str, str]:
    """Generate neutral (subject, body_text, body_html) for a filing or amendment alert."""
    corr_url = _corrections_url(portal_base_url)
    loc = _format_location(city, state)
    loc_suffix = f" ({loc})" if loc else ""

    if version_status in ("full_replacement", "delta_amendment"):
        subject = f"Amended Filing: {committee_name} — {agency_report_type_desc} (#{agency_filing_id})"
        delta_note = ""
        if prior_spent_cents is not None and spent_cents is not None:
            delta_note = (
                f"Cover-sheet expenditures changed from {format_cents(prior_spent_cents)} "
                f"to {format_cents(spent_cents)}; itemized records updated."
            )
        if prior_raised_cents is not None and raised_cents is not None:
            raised_delta = (
                f"Cover-sheet receipts changed from {format_cents(prior_raised_cents)} "
                f"to {format_cents(raised_cents)}."
            )
            delta_note = f"{raised_delta} {delta_note}".strip()
        if amendment_reason:
            delta_note = f"{delta_note} Stated amendment reason: {amendment_reason}".strip()
    else:
        subject = f"New Filing: {committee_name} — {agency_report_type_desc} (#{agency_filing_id})"
        delta_note = "New filing received; cover-sheet summary recorded."

    text_lines = [
        f"{committee_name}{loc_suffix} — {agency_report_type_desc} (Filing #{agency_filing_id})",
        f"Summary (as reported by the filer): Raised {format_cents(raised_cents)}, "
        f"Spent {format_cents(spent_cents)}, Cash on Hand {format_cents(cash_on_hand_cents)}.",
    ]
    if delta_note:
        text_lines.append(delta_note)
    text_lines.extend(
        [
            f"Official agency record: {official_url}",
            f"Corrections & public record policy: {corr_url}",
        ]
    )
    body_text = "\n".join(text_lines)

    body_html = (
        f"<article>"
        f"<h3>{html.escape(committee_name)}{html.escape(loc_suffix)} — "
        f"{html.escape(agency_report_type_desc)} (Filing #{html.escape(agency_filing_id)})</h3>"
        f"<p><strong>As reported by the filer:</strong> "
        f"Raised {html.escape(format_cents(raised_cents))} &middot; "
        f"Spent {html.escape(format_cents(spent_cents))} &middot; "
        f"Cash on Hand {html.escape(format_cents(cash_on_hand_cents))}.</p>"
        + (f"<p>{html.escape(delta_note)}</p>" if delta_note else "")
        + f"<p><a href=\"{html.escape(official_url)}\">View official agency filing</a> &middot; "
        f"<a href=\"{html.escape(corr_url)}\">Corrections log</a></p>"
        f"</article>"
    )
    return subject, body_text, body_html


def enqueue_unresolved_internal_alert(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    agency_filing_id: str,
    agency_amendment_id: str = "",
    committee_ns_id: str,
    committee_name: str,
    version_id: str,
    official_url: str,
    reason: str,
) -> int | None:
    """Log an internal-only alert for unresolved lineage without emailing reporters."""
    subject = f"[INTERNAL] Unresolved Lineage Withheld: {committee_name} (#{agency_filing_id})"
    body_text = (
        f"Internal notice: unresolved lineage for {committee_name} ({committee_ns_id}), "
        f"filing #{agency_filing_id}. Reason: {reason}. Totals withheld pending resolution. "
        f"Official URL: {official_url}"
    )
    body_html = (
        f"<p><strong>Internal notice:</strong> unresolved lineage for "
        f"{html.escape(committee_name)} ({html.escape(committee_ns_id)}), "
        f"filing #{html.escape(agency_filing_id)}. {html.escape(reason)}. "
        f"<a href=\"{html.escape(official_url)}\">Official agency record</a></p>"
    )
    content_hash = _hash_payload(f"unresolved_internal|{version_id}|{reason}")
    return enqueue_alert(
        conn,
        source_system=source_system,
        agency_filing_id=agency_filing_id,
        agency_amendment_id=agency_amendment_id,
        content_hash=content_hash,
        alert_kind="unresolved_internal",
        committee_ns_id=committee_ns_id,
        version_id=version_id,
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        status="pending",
    )


def build_missing_late_alert_copy(
    *,
    expected_id: int,
    committee_name: str,
    report_family: str,
    filing_year: int,
    due_at: datetime,
    status: str,
    official_url: str,
    city: str | None = None,
    state: str | None = None,
    portal_base_url: str | None = None,
) -> tuple[str, str, str, str]:
    corr_url = _corrections_url(portal_base_url)
    loc = _format_location(city, state)
    loc_suffix = f" ({loc})" if loc else ""
    due_str = due_at.date().isoformat()
    label = "Missing / Overdue Filing" if status == "missing_overdue" else "Late Filing Observed"
    subject = f"{label}: {committee_name} — {report_family} ({filing_year})"
    body_text = (
        f"{committee_name}{loc_suffix} — {report_family} ({filing_year}, due {due_str})\n"
        f"Status (as reported by the filer / agency calendar): {status}.\n"
        f"Official agency committee page: {official_url}\n"
        f"Corrections log: {corr_url}"
    )
    body_html = (
        f"<article>"
        f"<h3>{html.escape(label)}: {html.escape(committee_name)}{html.escape(loc_suffix)}</h3>"
        f"<p>Report family: {html.escape(report_family)} ({filing_year}), due {html.escape(due_str)}. "
        f"Status (as reported by the filer / agency calendar): <strong>{html.escape(status)}</strong>.</p>"
        f"<p><a href=\"{html.escape(official_url)}\">View official agency profile</a> &middot; "
        f"<a href=\"{html.escape(corr_url)}\">Corrections log</a></p>"
        f"</article>"
    )
    content_hash = _hash_payload(f"missing_late|{expected_id}|{status}|{due_str}")
    return subject, body_text, body_html, content_hash


def build_new_committee_alert_copy(
    *,
    committee_ns_id: str,
    committee_name: str,
    committee_type: str,
    office_sought: str | None,
    organization_date: date | None,
    official_url: str,
    city: str | None = None,
    state: str | None = None,
    portal_base_url: str | None = None,
) -> tuple[str, str, str, str]:
    corr_url = _corrections_url(portal_base_url)
    loc = _format_location(city, state)
    loc_suffix = f" ({loc})" if loc else ""
    org_str = organization_date.isoformat() if organization_date else "recent"
    office_str = office_sought or "Unspecified office"
    subject = f"New Committee Registration: {committee_name} ({committee_type})"
    body_text = (
        f"{committee_name}{loc_suffix} registered as {committee_type} "
        f"(office: {office_str}; organized {org_str}, as reported by the filer).\n"
        f"Official agency committee page: {official_url}\n"
        f"Corrections log: {corr_url}"
    )
    body_html = (
        f"<article>"
        f"<h3>New Committee Registration: {html.escape(committee_name)}{html.escape(loc_suffix)}</h3>"
        f"<p>Type: {html.escape(committee_type)} &middot; Office: {html.escape(office_str)} &middot; "
        f"Organized: {html.escape(org_str)} (as reported by the filer).</p>"
        f"<p><a href=\"{html.escape(official_url)}\">View official agency profile</a> &middot; "
        f"<a href=\"{html.escape(corr_url)}\">Corrections log</a></p>"
        f"</article>"
    )
    content_hash = _hash_payload(f"new_committee|{committee_ns_id}|{org_str}")
    return subject, body_text, body_html, content_hash


def build_targeted_ie_alert_copy(
    *,
    committee_name: str,
    agency_filing_id: str,
    amount_cents: int,
    targeted_candidate_name: str | None,
    is_supported: bool | None,
    tx_date: date | None,
    official_url: str,
    city: str | None = None,
    state: str | None = None,
    purpose_description: str | None = None,
    portal_base_url: str | None = None,
) -> tuple[str, str, str, str]:
    corr_url = _corrections_url(portal_base_url)
    loc = _format_location(city, state)
    loc_suffix = f" ({loc})" if loc else ""
    stance = (
        "Supporting"
        if is_supported is True
        else ("Opposing" if is_supported is False else "Regarding")
    )
    target = targeted_candidate_name or "Unspecified candidate"
    date_str = tx_date.isoformat() if tx_date else "date not specified"
    subject = f"Targeted Independent Expenditure: {committee_name} — {stance} {target} ({format_cents(amount_cents)})"
    body_text = (
        f"{committee_name}{loc_suffix} reported {format_cents(amount_cents)} "
        f"{stance.lower()} {target} on {date_str} (as reported by the filer).\n"
        + (f"Purpose: {purpose_description}\n" if purpose_description else "")
        + f"Official agency record: {official_url}\nCorrections log: {corr_url}"
    )
    body_html = (
        f"<article>"
        f"<h3>Targeted IE: {html.escape(committee_name)}{html.escape(loc_suffix)}</h3>"
        f"<p><strong>As reported by the filer:</strong> {html.escape(format_cents(amount_cents))} "
        f"{html.escape(stance.lower())} {html.escape(target)} on {html.escape(date_str)}.</p>"
        + (f"<p>Purpose: {html.escape(purpose_description)}</p>" if purpose_description else "")
        + f"<p><a href=\"{html.escape(official_url)}\">View official agency filing</a> &middot; "
        f"<a href=\"{html.escape(corr_url)}\">Corrections log</a></p>"
        f"</article>"
    )
    content_hash = _hash_payload(
        f"targeted_ie|{agency_filing_id}|{target}|{stance}|{amount_cents}|{date_str}"
    )
    return subject, body_text, body_html, content_hash


def preview_digests(
    conn: psycopg.Connection[Any],
    *,
    source_system: str | None = None,
    mark_previewed: bool = True,
    limit: int = 50,
) -> list[DigestPreviewItem]:
    """
    Fetch dry-run digest items from v_digests_preview (excluding suppressed and unresolved_internal)
    and optionally transition 'pending' rows to 'previewed' without sending external emails.
    """
    with conn.cursor() as cur:
        if source_system:
            cur.execute(
                """
                SELECT alert_id, source_system, alert_kind, committee_ns_id, committee_name,
                       version_id, subject, body_text, body_html, status, created_at
                FROM v_digests_preview
                WHERE source_system = %s
                ORDER BY created_at DESC, alert_id DESC
                LIMIT %s;
                """,
                (source_system, limit),
            )
        else:
            cur.execute(
                """
                SELECT alert_id, source_system, alert_kind, committee_ns_id, committee_name,
                       version_id, subject, body_text, body_html, status, created_at
                FROM v_digests_preview
                ORDER BY created_at DESC, alert_id DESC
                LIMIT %s;
                """,
                (limit,),
            )
        rows = cur.fetchall()

        if mark_previewed and rows:
            pending_ids = [int(r["alert_id"]) for r in rows if r["status"] == "pending"]
            if pending_ids:
                cur.execute(
                    """
                    UPDATE alert_outbox
                    SET status = 'previewed'
                    WHERE alert_id = ANY(%s)
                      AND status = 'pending';
                    """,
                    (pending_ids,),
                )
                for r in rows:
                    if r["status"] == "pending":
                        r["status"] = "previewed"

    return [DigestPreviewItem(**row) for row in rows]


def render_digest_bundle(items: Sequence[DigestPreviewItem]) -> tuple[str, str]:
    """Render combined plain-text and HTML dry-run digest preview."""
    if not items:
        return (
            "Open Disclosure Portal — Dry-Run Digest Preview\nNo pending or previewed alerts.",
            "<html><body><h1>Open Disclosure Portal — Dry-Run Digest Preview</h1>"
            "<p>No pending or previewed alerts.</p></body></html>",
        )

    text_blocks = ["Open Disclosure Portal — Dry-Run Digest Preview (as reported by the filer)", ""]
    html_blocks = [
        "<html><body>",
        "<h1>Open Disclosure Portal — Dry-Run Digest Preview</h1>",
        "<p><em>All figures below are presented as reported by the filer. "
        "No external emails are transmitted in dry-run mode.</em></p>",
    ]
    for item in items:
        text_blocks.append(f"[{item.alert_kind.upper()}] {item.subject}")
        text_blocks.append(item.body_text)
        text_blocks.append("-" * 60)
        html_blocks.append(item.body_html)
        html_blocks.append("<hr />")
    html_blocks.append("</body></html>")
    return "\n".join(text_blocks), "\n".join(html_blocks)
