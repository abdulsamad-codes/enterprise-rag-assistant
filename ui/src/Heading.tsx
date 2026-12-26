import { useEffect, useRef, type ReactNode } from "react";

/** The title of a screen. It takes the focus when the screen changed, so a screen reader reads it. */
export function Heading({ focus, className, children }: {
  focus: boolean; className?: string; children: ReactNode;
}) {
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (focus) title.current?.focus();
  }, [focus]);
  return <h1 ref={title} className={className} tabIndex={-1}>{children}</h1>;
}
