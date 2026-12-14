import type { DiffSection } from "./types";

export function DiffLines({ lines }: { lines: DiffSection["lines"] }) {
  return (
    <ol className="diff">
      {lines.map((line, i) => (
        <li key={i} className={`diff__line diff__line--${line.kind}`}>
          <span
            className="diff__sign"
            aria-label={
              line.kind === "add"
                ? "新增"
                : line.kind === "del"
                  ? "删除"
                  : "未改"
            }
          >
            {line.kind === "add" ? "+" : line.kind === "del" ? "−" : ""}
          </span>
          <span className="diff__text">{line.text}</span>
        </li>
      ))}
    </ol>
  );
}
