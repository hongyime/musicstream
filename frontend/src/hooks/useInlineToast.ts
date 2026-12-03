import { useCallback, useEffect, useRef, useState } from 'react';

export type ToastTone = 'success' | 'error';
export interface Toast { message: string; tone: ToastTone }

/** Non-blocking replacement for the browser alert dialog: a message shown in place. */
export function useInlineToast(timeoutMs = 6000) {
  const [toast, setToast] = useState<Toast | null>(null);
  const timer = useRef<number | null>(null);

  const show = useCallback((message: string, tone: ToastTone = 'success') => {
    if (timer.current) window.clearTimeout(timer.current);
    setToast({ message, tone });
    timer.current = window.setTimeout(() => setToast(null), timeoutMs);
  }, [timeoutMs]);

  useEffect(() => () => { if (timer.current) window.clearTimeout(timer.current); }, []);
  return { toast, show };
}
