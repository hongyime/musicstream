import type { Toast } from '../hooks/useInlineToast';

export function InlineToast({ toast }: { toast: Toast | null }) {
  if (!toast) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      className={`text-xs rounded px-3 py-2 border ${
        toast.tone === 'error'
          ? 'text-error bg-error/10 border-error/20'
          : 'text-success bg-success/10 border-success/20'
      }`}
    >
      {toast.message}
    </div>
  );
}

/** Non-blocking replacement for the browser confirm dialog: an inline Confirm / Cancel row. */
export function InlineConfirm({ prompt, onConfirm, onCancel }: {
  prompt: string; onConfirm: () => void; onCancel: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs bg-warning/10 border border-warning/20 rounded px-3 py-2">
      <span className="text-primary">{prompt}</span>
      <button type="button" onClick={onConfirm} className="px-2 py-1 rounded bg-error/80 text-white">Confirm</button>
      <button type="button" onClick={onCancel} className="px-2 py-1 rounded text-secondary underline">Cancel</button>
    </div>
  );
}
