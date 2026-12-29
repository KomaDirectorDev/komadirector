import { Fragment } from "react";
import { useUi } from "../../state/ui.ts";
import { type DroppedInput, droppedByGap } from "./droppedInputs.ts";

/** Says which input was dropped because its gap or key is gone, with the text to copy, until it is dismissed. */
export function DroppedInputs() {
  const dropped = useUi((s) => s.droppedInputs);
  const dismiss = useUi((s) => s.dismissDroppedInputs);
  if (dropped.length === 0) return null;
  const groups = droppedByGap(dropped).flatMap(([gap, inputs]) => {
    const byReason = new Map<"gap" | "key", DroppedInput[]>();
    for (const input of inputs) {
      const reason = input.reason ?? "gap";
      byReason.set(reason, [...(byReason.get(reason) ?? []), input]);
    }
    return [...byReason].map(([reason, items]) => ({ gap, reason, items }));
  });
  return (
    <div className="banner row dropped-inputs" role="status" data-testid="dropped-inputs">
      <div>
        {groups.map(({ gap, reason, items }) => (
          <p key={`${gap}:${reason}`}>
            {reason === "key"
              ? `${items.length === 1 ? "A key" : "Keys"} of the gap ${gap.replace("->", "→")} ${items.length === 1 ? "is" : "are"} gone.`
              : `The cuts changed and the gap ${gap.replace("->", "→")} is gone.`}{" "}
            Not applied, so dropped:{" "}
            {items.map(({ what, text }, i) => (
              <Fragment key={i}>
                {i > 0 ? ", " : ""}
                {what}
                {text === null ? "" : <> <q>{text === "" ? "(empty)" : text}</q></>}
              </Fragment>
            ))}
            .
          </p>
        ))}
      </div>
      <button type="button" data-testid="dismiss-dropped-inputs" onClick={dismiss}>
        Dismiss
      </button>
    </div>
  );
}
