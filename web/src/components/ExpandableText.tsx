import { useEffect, useLayoutEffect, useRef, useState } from "react";

interface ExpandableTextProps {
  readonly text: string;
  readonly lines: 2 | 3;
  readonly resetKey?: string;
  readonly className?: string;
  readonly fallbackChars?: number;
}

export function ExpandableText({
  text,
  lines,
  resetKey,
  className = "",
  fallbackChars,
}: ExpandableTextProps) {
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);
  const textRef = useRef<HTMLDivElement | null>(null);

  const charThreshold = fallbackChars ?? (lines === 3 ? 68 : 90);

  useEffect(() => {
    setExpanded(false);
  }, [resetKey, text]);

  useLayoutEffect(() => {
    const el = textRef.current;
    if (!el) {
      return;
    }

    function measure() {
      const node = textRef.current;
      if (!node) {
        return;
      }
      if (node.clientHeight > 0) {
        setOverflowing(node.scrollHeight > node.clientHeight + 1);
      } else {
        const lineCount = text.split("\n").length;
        setOverflowing(text.length > charThreshold || lineCount > lines);
      }
    }

    measure();

    if (typeof ResizeObserver === "function") {
      const observer = new ResizeObserver(measure);
      observer.observe(el);
      return () => observer.disconnect();
    }
    return undefined;
  }, [text, lines, charThreshold, expanded]);

  const showToggle = expanded || overflowing;
  const clampClass = expanded ? "" : lines === 2 ? " clamp-2" : " clamp-3";

  return (
    <div className="expandable-text-wrap">
      <div
        ref={textRef}
        className={`clamp-text${clampClass}${className ? ` ${className}` : ""}`}
      >
        {text}
      </div>
      {showToggle && (
        <button
          type="button"
          className="btn-inline-toggle"
          aria-expanded={expanded}
          onClick={() => setExpanded((prev) => !prev)}
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      )}
    </div>
  );
}
