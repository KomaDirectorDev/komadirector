import type { Schema } from "@komadirector/core-client";

export function ModelLicence({ licence, className }: { licence?: Schema<"ModelLicence">; className?: string }) {
  if (!licence) return <span className={className}>Model licence unknown</span>;
  const label = licence.name ?? (licence.status === "none" ? "No model or service" : "Model licence unknown");
  if (licence.status !== "declared" && !licence.notes) {
    return <span className={className}>{label}</span>;
  }
  const restrictions = [
    licence.nonCommercial && "Non-commercial use only",
    licence.noServiceUse && "Service use restricted",
    licence.attributionRequired && "Attribution required",
  ].filter(Boolean);
  const hasUnknownRestrictions = licence.status === "declared" &&
    [licence.nonCommercial, licence.noServiceUse, licence.attributionRequired].some((flag) => flag == null);
  return (
    <details className={className}>
      <summary>{label}{restrictions.length > 0 && <> · {restrictions.join(" · ")}</>}</summary>
      {licence.url && <div style={{ overflowWrap: "anywhere" }}>{licence.url}</div>}
      {licence.notes && <div>{licence.notes}</div>}
      {hasUnknownRestrictions && <div>Some usage restrictions are unspecified. See the source terms for details.</div>}
    </details>
  );
}
