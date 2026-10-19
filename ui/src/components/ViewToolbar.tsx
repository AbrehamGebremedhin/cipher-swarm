import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

/** The run view's tab row has a slot on its right; each view puts its own controls there, so tabs and controls
 * share one row instead of stacking two. */
export const ToolbarSlot = createContext<HTMLElement | null>(null);

export function ViewToolbar({ children }: { children: ReactNode }) {
  const el = useContext(ToolbarSlot);
  return el ? createPortal(<div className="vt">{children}</div>, el) : null;
}

/** One legend control for every view: an "i" button that opens the key in a popover. */
export function Legend({ children, label = "Legend" }: { children: ReactNode; label?: string }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent | KeyboardEvent) => {
      if (e instanceof KeyboardEvent ? e.key === "Escape" : !box.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", close);
    };
  }, [open]);
  return (
    <div className="legend-pop" ref={box}>
      <button className="btn icon ghost" aria-expanded={open} aria-label={label} title={label} onClick={() => setOpen(!open)}>
        <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">
          <circle cx="8" cy="8" r="6.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
          <path d="M8 7v4.2" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
          <circle cx="8" cy="4.8" r="1" fill="currentColor" />
        </svg>
      </button>
      {open && (
        <div className="legend-panel" role="dialog" aria-label={label}>
          {children}
        </div>
      )}
    </div>
  );
}

export function Key({ glyph, children }: { glyph: ReactNode; children: ReactNode }) {
  return (
    <div className="key">
      <span className="key-glyph" aria-hidden="true">
        {glyph}
      </span>
      <span>{children}</span>
    </div>
  );
}
