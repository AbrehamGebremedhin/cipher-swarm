import type { ViewId } from "../components/RunView";
import type { RunSession } from "../engine/session";
import type { Select } from "../selection";

export function ReportOverlay({ onClose }: { session: RunSession; onClose: () => void; select: Select; setView: (v: ViewId) => void }) {
  return (
    <div className="overlay" role="dialog" aria-modal="true" aria-label="Final report">
      <button className="btn" onClick={onClose}>Close</button>
    </div>
  );
}
