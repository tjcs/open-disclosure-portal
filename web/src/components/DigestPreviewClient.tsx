"use client";

import { useState } from "react";

function sanitizeDigestHtml(html: string): string {
  return html
    .replace(/<script[\s\S]*?>[\s\S]*?<\/script>/gi, "")
    .replace(/<iframe[\s\S]*?>[\s\S]*?<\/iframe>/gi, "")
    .replace(/\son[a-z]+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi, "")
    .replace(/javascript:/gi, "");
}

export function DigestPreviewClient({
  alertId,
  subject,
  bodyHtml,
  bodyText,
}: {
  alertId: number;
  subject: string;
  bodyHtml: string;
  bodyText: string;
}) {
  const [mode, setMode] = useState<"html" | "text">("html");
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    const content = mode === "html" ? `${subject}\n\n${bodyHtml}` : `${subject}\n\n${bodyText}`;
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div>
      <div className="actions-row" style={{ marginBottom: "0.75rem" }}>
        <button
          type="button"
          className="btn btn-secondary"
          aria-pressed={mode === "html"}
          onClick={() => setMode("html")}
        >
          HTML Preview
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          aria-pressed={mode === "text"}
          onClick={() => setMode("text")}
        >
          Plain-Text Preview
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          onClick={handleCopy}
        >
          {copied ? "Copied to Clipboard" : `Copy ${mode.toUpperCase()} (#${alertId})`}
        </button>
      </div>

      {mode === "html" ? (
        <div
          className="digest-html-frame"
          dangerouslySetInnerHTML={{ __html: sanitizeDigestHtml(bodyHtml) }}
        />
      ) : (
        <pre className="digest-text-pre">{bodyText}</pre>
      )}
    </div>
  );
}
