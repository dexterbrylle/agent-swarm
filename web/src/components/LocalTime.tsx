import type { CSSProperties } from "react";
import { formatLocalTime } from "../format";

interface LocalTimeProps {
  readonly value: string | null | undefined;
  readonly className?: string;
  readonly style?: CSSProperties;
  readonly fallback?: string;
}

export function LocalTime({ value, className, style, fallback = "—" }: LocalTimeProps) {
  const formatted = formatLocalTime(value);
  if (!formatted) {
    return (
      <span className={className} style={style}>
        {fallback}
      </span>
    );
  }
  return (
    <time
      dateTime={formatted.dateTime ?? undefined}
      title={formatted.title}
      className={className}
      style={style}
    >
      {formatted.text}
    </time>
  );
}
