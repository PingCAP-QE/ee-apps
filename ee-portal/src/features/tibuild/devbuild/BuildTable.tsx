import ArrowDownwardRounded from "@mui/icons-material/ArrowDownwardRounded";
import ArrowUpwardRounded from "@mui/icons-material/ArrowUpwardRounded";
import MoreVertRounded from "@mui/icons-material/MoreVertRounded";
import { IconButton } from "@mui/material";
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import type { DevBuild } from "../api/devbuild";
import { BuildColumnChooser, BuildColumnMenu } from "./BuildColumnMenu";
import { BuildStatusChip } from "./BuildUI";
import { columns, defaultLayout, loadColumnLayout, maxColumnWidth, saveColumnLayout, type ColumnID, type Direction } from "./buildColumns";
import { formatTimestamp } from "./display";

type TableProps = {
  rows: readonly DevBuild[];
  label: string;
  direction: Direction;
  onSort: (direction: Direction) => void;
  filters: Partial<Record<ColumnID, ReactNode>>;
  productLabels: ReadonlyMap<string, string>;
  buildLink: (build: DevBuild) => ReactNode;
  creatorLink: (creator: string) => ReactNode;
};

export function BuildTable({ rows, label, direction, onSort, filters, productLabels, buildLink, creatorLink }: TableProps) {
  const [layout, setLayout] = useState(loadColumnLayout);
  const [menu, setMenu] = useState<{ anchor: HTMLButtonElement; column: typeof columns[number] } | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [viewportWidth, setViewportWidth] = useState(0);
  const viewport = useRef<HTMLDivElement>(null);
  const table = useRef<HTMLTableElement>(null);

  useEffect(() => saveColumnLayout(layout), [layout]);
  useEffect(() => {
    const node = viewport.current!;
    const observer = new ResizeObserver(() => setViewportWidth(node.clientWidth));
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  const visible = columns.filter(({ id }) => !layout.hidden.includes(id));
  const left = visible.filter(({ id }) => layout.pins[id] === "left");
  const middle = visible.filter(({ id }) => !layout.pins[id]);
  const right = visible.filter(({ id }) => layout.pins[id] === "right");
  const ordered = [...left, ...middle, ...right];
  const width = (column: typeof columns[number]) => layout.widths[column.id] ?? column.width;
  const totalWidth = ordered.reduce((sum, column) => sum + width(column), 0);
  const pinnedWidth = [...left, ...right].reduce((sum, column) => sum + width(column), 0);
  // Leave room to scroll the unpinned cells when several wide columns are pinned.
  const sticky = pinnedWidth <= viewportWidth - 120;
  const offsets = new Map<ColumnID, CSSProperties>();
  if (sticky) {
    let offset = 0;
    for (const column of left) {
      offsets.set(column.id, { left: offset });
      offset += width(column);
    }
    offset = 0;
    for (const column of [...right].reverse()) {
      offsets.set(column.id, { right: offset });
      offset += width(column);
    }
  }

  function autosize(id?: ColumnID) {
    const node = table.current!;
    const target = id ? visible.filter((column) => column.id === id) : visible;
    const widths = { ...layout.widths };
    node.classList.add("measuring-build-columns");
    try {
      for (const column of target) {
        const cells = node.querySelectorAll<HTMLElement>(`[data-build-column="${column.id}"] > .build-cell-content`);
        const contentWidth = Math.max(0, ...Array.from(cells, (cell) => cell.getBoundingClientRect().width));
        widths[column.id] = Math.min(maxColumnWidth, Math.max(column.min, Math.ceil(contentWidth) + 24));
      }
    } finally {
      node.classList.remove("measuring-build-columns");
    }
    setLayout({ ...layout, widths });
  }

  function cellContent(build: DevBuild): Record<ColumnID, ReactNode> {
    return {
      build: <>{buildLink(build)}<code className="git-ref">{build.spec.gitRef}</code>
        {build.spec.scenario === "gsa" && build.spec.githubRepo && <code className="git-ref">{build.spec.githubRepo}</code>}
      </>,
      product: productLabels.get(build.spec.product) ?? build.spec.product,
      status: <BuildStatusChip status={build.status.status} />,
      platform: <code>{build.spec.platform ?? "—"}</code>,
      creator: creatorLink(build.meta.createdBy) || "—",
      created: <time dateTime={build.meta.createdAt}>{formatTimestamp(build.meta.createdAt)}</time>,
    };
  }

  return (
    <>
      <div className="build-table-scroll" ref={viewport} tabIndex={0} role="region" aria-label={`${label} table`}>
        <table className="desktop-table" ref={table} style={{ minWidth: totalWidth }}>
          <colgroup>
            {ordered.map((column) => <col key={column.id} style={{ width: width(column) }} />)}
          </colgroup>
          <thead>
            <tr>{ordered.map((column) => {
              const sorted = column.id === "created";
              const offset = offsets.get(column.id);
              return (
                <th key={column.id} data-build-column={column.id} scope="col" style={offset}
                  className={offset ? "pinned-build-cell" : undefined}
                  aria-sort={sorted ? direction === "asc" ? "ascending" : "descending" : undefined}
                >
                  <div className="build-cell-content build-table-heading">
                    <span className={sorted ? "sorted-build-column" : undefined}>{column.label}
                      {sorted && (direction === "asc" ? <ArrowUpwardRounded /> : <ArrowDownwardRounded />)}
                    </span>
                    <div className="build-header-actions">
                      {filters[column.id]}
                      <IconButton size="small" aria-label={`${column.label} column menu`} aria-haspopup="menu"
                        aria-expanded={menu?.column.id === column.id} title={`${column.label} column menu`}
                        onClick={(event) => setMenu({ anchor: event.currentTarget, column })}
                      >
                        <MoreVertRounded fontSize="small" />
                      </IconButton>
                    </div>
                  </div>
                </th>
              );
            })}</tr>
          </thead>
          <tbody>
            {rows.map((build) => {
              const content = cellContent(build);
              return (
                <tr key={build.id}>{ordered.map(({ id }) => {
                  const offset = offsets.get(id);
                  return <td key={id} data-build-column={id} style={offset} className={offset ? "pinned-build-cell" : undefined}>
                    <div className="build-cell-content">{content[id]}</div>
                  </td>;
                })}</tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {menu && <BuildColumnMenu
        {...menu}
        direction={direction}
        pin={layout.pins[menu.column.id]}
        onClose={() => setMenu(null)}
        onSort={onSort}
        onPin={(pin) => {
          const pins = { ...layout.pins };
          if (pin) pins[menu.column.id] = pin;
          else delete pins[menu.column.id];
          setLayout({ ...layout, pins });
        }}
        onAutosize={autosize}
        onChoose={() => setChoosing(true)}
        onReset={() => setLayout(defaultLayout)}
      />}
      <BuildColumnChooser
        open={choosing}
        hidden={layout.hidden}
        onChange={(id) => setLayout({ ...layout, hidden: layout.hidden.includes(id) ? layout.hidden.filter((item) => item !== id) : [...layout.hidden, id] })}
        onClose={() => setChoosing(false)}
      />
    </>
  );
}
