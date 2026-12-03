import React from "react";

const LABELS = {
  building: "Building",
  review: "Needs review",
  live: "Live",
  failed: "Failed",
};

export default function StatusBadge({ status }) {
  return <span className={`badge badge-${status}`}>{LABELS[status] || status}</span>;
}
