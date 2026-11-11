import type { ReactNode } from "react";
import { ErrorBoundary } from "./ErrorBoundary";

export function Modal(props: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  narrow?: boolean;
}) {
  return (
    <div
      className="modal-overlay"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) props.onClose();
      }}
    >
      <div className={`modal ${props.narrow ? "narrow" : ""}`}>
        <div className="modal-head">
          <span>{props.title}</span>
          <button className="x" onClick={props.onClose} aria-label="Close">✕</button>
        </div>
        {/* =============================================================================
        // [MODIFIED 2026-11-12]: Wrap Modal Children in ErrorBoundary
        // ORIGINAL INTENT: Unwrapped children; any render error unmounted the root React app tree.
        // REASON FOR CHANGE: Prevent screen blackout / freeze on malformed payload rendering.
        // SAFE ROLLBACK: Previous {props.children} directly below.
        // -----------------------------------------------------------------------------
        // [PREVIOUS CODE - PRESERVED]:
        // {props.children}
        // -----------------------------------------------------------------------------
        // [NEW CODE]: */}
        <ErrorBoundary fallbackTitle={`Error in ${props.title}`}>
          {props.children}
        </ErrorBoundary>
        {/* ============================================================================= */}
      </div>
    </div>
  );
}
