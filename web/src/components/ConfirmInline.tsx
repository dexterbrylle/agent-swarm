import { useEffect, useRef } from "react";

interface ConfirmInlineProps {
  readonly message: string;
  readonly confirmLabel: string;
  readonly busy: boolean;
  readonly busyLabel: string;
  readonly reason?: string;
  readonly onReasonChange?: (value: string) => void;
  readonly onConfirm: () => void;
  readonly onCancel: () => void;
}

export function ConfirmInline({
  message,
  confirmLabel,
  busy,
  busyLabel,
  reason,
  onReasonChange,
  onConfirm,
  onCancel,
}: ConfirmInlineProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    containerRef.current?.focus();
  }, []);

  return (
    <div
      ref={containerRef}
      tabIndex={-1}
      className="confirm-inline"
      role="region"
      aria-label="Confirmation required"
      onKeyDown={(e) => {
        if (e.key === "Escape" && !busy) {
          e.preventDefault();
          e.stopPropagation();
          onCancel();
        }
      }}
    >
      <div>{message}</div>
      {onReasonChange !== undefined && (
        <label className="form-field">
          <span>Reason (optional)</span>
          <input
            type="text"
            value={reason ?? ""}
            onChange={(e) => onReasonChange(e.target.value)}
            disabled={busy}
            placeholder="Why are you stopping this?"
          />
        </label>
      )}
      <div className="confirm-inline-actions">
        <button type="button" className="btn-danger" onClick={onConfirm} disabled={busy}>
          {busy ? busyLabel : confirmLabel}
        </button>
        <button type="button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
      </div>
    </div>
  );
}
