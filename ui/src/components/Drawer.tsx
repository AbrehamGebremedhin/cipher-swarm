import type { ViewProps } from "./RunView";

export function Drawer({ selected, onClose }: ViewProps & { onClose: () => void }) {
  return (
    <aside className="drawer" aria-label="Details">
      <button className="btn" onClick={onClose}>Close</button>
      <pre className="code">{JSON.stringify(selected, null, 2)}</pre>
    </aside>
  );
}
