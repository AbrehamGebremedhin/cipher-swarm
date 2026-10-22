import { useEffect, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";

/** A bottom sheet for phones: details slide up over the view instead of being drawn on top of it.
 * Drag the handle down (or tap the scrim, the close button or Esc) to close; the body scrolls on its own. */
export function Sheet({ label, onClose, children, className = "" }: { label: string; onClose: () => void; children: ReactNode; className?: string }) {
  const panel = useRef<HTMLDivElement>(null);
  const drag = useRef<{ y: number; t: number; id: number } | null>(null);
  const [dy, setDy] = useState(0);
  // The scrim closes the sheet only for a press that began on it. A tap that opens the sheet on pointerup (the
  // 3D stage, the task graph) is followed by the browser's click at the same spot, which now lands on the scrim:
  // without this check that click closed the sheet before it was ever seen.
  const pressedScrim = useRef(false);
  useEffect(() => {
    panel.current?.focus();
  }, []);

  const onDown = (e: React.PointerEvent) => {
    if ((e.target as HTMLElement).closest("button")) return;
    drag.current = { y: e.clientY, t: performance.now(), id: e.pointerId };
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  };
  const onMove = (e: React.PointerEvent) => {
    if (drag.current?.id === e.pointerId) setDy(Math.max(0, e.clientY - drag.current.y));
  };
  const onUp = (e: React.PointerEvent) => {
    const d = drag.current;
    if (!d || d.id !== e.pointerId) return;
    drag.current = null;
    const dist = Math.max(0, e.clientY - d.y);
    const speed = dist / Math.max(1, performance.now() - d.t); // px per ms
    if (dist > 90 || (dist > 24 && speed > 0.6)) onClose();
    else setDy(0);
  };

  return createPortal(
    <div className={`sheet-layer ${className}`}>
      <div
        className="sheet-scrim"
        onPointerDown={() => (pressedScrim.current = true)}
        onClick={() => {
          if (pressedScrim.current) onClose();
          pressedScrim.current = false;
        }}
        aria-hidden="true"
      />
      <div
        className={`sheet ${dy ? "dragging" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-label={label}
        ref={panel}
        tabIndex={-1}
        style={dy ? { transform: `translateY(${dy}px)` } : undefined}
      >
        <div className="sheet-grip" onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={onUp}>
          <span className="sheet-handle" aria-hidden="true" />
          <button className="btn icon ghost sheet-close" onClick={onClose} aria-label={`Close ${label.toLowerCase()} (Esc)`}>
            ✕
          </button>
        </div>
        <div className="sheet-body">{children}</div>
      </div>
    </div>,
    document.body,
  );
}
