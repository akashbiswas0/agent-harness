import type { ReactNode } from "react";

/**
 * A term with its explanation. The "?" mark makes it obvious that help exists; the text
 * shows on hover and on keyboard focus.
 */
export function Tip({
  text,
  children,
  align = "left",
}: {
  text: string;
  children?: ReactNode;
  /** Which edge of the term the bubble lines up with. Use "right" near the page's right edge. */
  align?: "left" | "right";
}) {
  return (
    <span className={`tip${align === "right" ? " tip-right" : ""}`} tabIndex={0}>
      {children ? <span className="tip-term">{children}</span> : null}
      <span className="tip-mark" aria-hidden>
        ?
      </span>
      <span className="tip-bubble" role="tooltip">
        {text}
      </span>
    </span>
  );
}
