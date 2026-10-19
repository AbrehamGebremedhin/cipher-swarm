export type Selection =
  | { type: "task"; ti: number }
  | { type: "worker"; w: number }
  | { type: "event"; i: number }
  | { type: "anchor"; no: number }
  | { type: "forecast"; qid: string }
  | { type: "report" };

export type Select = (s: Selection | null) => void;

export const sameSelection = (a: Selection | null, b: Selection | null): boolean =>
  JSON.stringify(a) === JSON.stringify(b);
