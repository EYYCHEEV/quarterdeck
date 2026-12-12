import { type Block, type Inline, layoutMermaid, parseMarkdown } from "@quarterdeck/client-runtime";
import { memo, type ReactNode, useId, useState } from "react";

import { copyText } from "../../state/app.ts";

const inline = (item: Inline, index: number): ReactNode => {
  switch (item.t) {
    case "text":
      return item.text;
    case "code":
      return <code key={index}>{item.text}</code>;
    case "strong":
      return <strong key={index}>{item.kids.map(inline)}</strong>;
    case "em":
      return <em key={index}>{item.kids.map(inline)}</em>;
    case "link":
      return item.href.startsWith("/") ? (
        <a key={index} href={item.href}>
          {item.kids.map(inline)}
        </a>
      ) : (
        <a key={index} href={item.href} target="_blank" rel="noreferrer noopener">
          {item.kids.map(inline)}
        </a>
      );
    case "mention":
      return (
        <span key={index} className="qd-mention">
          @{item.name}
        </span>
      );
    case "br":
      return "\n";
  }
};

function CodeBlock(props: { readonly lang: string; readonly text: string; readonly note: string }) {
  const [copied, setCopied] = useState(false);
  const copy = (): void => {
    void copyText(props.text).then((done) => {
      setCopied(done);
      setTimeout(() => setCopied(false), 1600);
    });
  };
  return (
    <div className="qd-code" data-block="code">
      <div className="qd-code-head" data-chrome="">
        <span>{props.note === "" ? props.lang || "code" : props.note}</span>
        <button type="button" className="qd-key" data-testid="code-copy" onClick={copy}>
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre>
        <code>{props.text}</code>
      </pre>
    </div>
  );
}

function Diagram(props: { readonly text: string }) {
  const arrow = useId();
  const diagram = layoutMermaid(props.text);
  if (diagram === null) return <CodeBlock lang="mermaid" text={props.text} note="Diagram shown as source" />;
  return (
    <figure className="qd-diagram" data-testid="diagram" data-chrome="">
      <svg
        viewBox={`0 0 ${diagram.width} ${diagram.height}`}
        width={diagram.width}
        height={diagram.height}
        role="img"
        aria-label={`Diagram: ${diagram.nodes.map((node) => node.label).join(", ")}`}
      >
        <defs>
          <marker id={arrow} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">
            <path d="M0 0 10 5 0 10z" />
          </marker>
        </defs>
        {diagram.edges.map((edge, index) => {
          const from = edge.points[0] ?? [0, 0];
          const to = edge.points.at(-1) ?? from;
          return (
            <g key={index}>
              <line x1={from[0]} y1={from[1]} x2={to[0]} y2={to[1]} markerEnd={edge.arrow ? `url(#${arrow})` : undefined} />
              {edge.label === "" ? null : (
                <text x={(from[0] + to[0]) / 2 + 6} y={(from[1] + to[1]) / 2 + 4}>
                  {edge.label}
                </text>
              )}
            </g>
          );
        })}
        {diagram.nodes.map((node) => (
          <g key={node.id}>
            {node.shape === "diamond" ? (
              <polygon
                points={`${node.x + node.w / 2},${node.y} ${node.x + node.w},${node.y + node.h / 2} ${node.x + node.w / 2},${node.y + node.h} ${node.x},${node.y + node.h / 2}`}
              />
            ) : (
              <rect x={node.x} y={node.y} width={node.w} height={node.h} rx={node.shape === "round" ? 14 : 2} />
            )}
            <text x={node.x + node.w / 2} y={node.y + node.h / 2 + 4} textAnchor="middle">
              {node.label}
            </text>
          </g>
        ))}
      </svg>
    </figure>
  );
}

const block = (item: Block, index: number): ReactNode => {
  switch (item.t) {
    case "p":
      return <p key={index}>{item.kids.map(inline)}</p>;
    case "h":
      return (
        <h3 key={index} data-level={item.level}>
          {item.kids.map(inline)}
        </h3>
      );
    case "code":
      return <CodeBlock key={index} lang={item.lang} text={item.text} note="" />;
    case "mermaid":
      return <Diagram key={index} text={item.text} />;
    case "quote":
      return <blockquote key={index}>{item.kids.map(block)}</blockquote>;
    case "list":
      return item.ordered ? (
        <ol key={index}>
          {item.items.map((kids, at) => (
            <li key={at}>{kids.map(inline)}</li>
          ))}
        </ol>
      ) : (
        <ul key={index}>
          {item.items.map((kids, at) => (
            <li key={at}>{kids.map(inline)}</li>
          ))}
        </ul>
      );
    case "rule":
      return <hr key={index} />;
  }
};

export const Markdown = memo(function Markdown(props: { readonly text: string }) {
  return <>{parseMarkdown(props.text).map(block)}</>;
});
