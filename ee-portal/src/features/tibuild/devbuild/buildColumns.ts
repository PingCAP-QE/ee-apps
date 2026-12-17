export const columns = [
  { id: "build", label: "Build / Git ref", min: 145, width: 230 },
  { id: "product", label: "Product", min: 120, width: 150 },
  { id: "status", label: "Status", min: 115, width: 155 },
  { id: "platform", label: "Platform", min: 100, width: 112 },
  { id: "creator", label: "Created by", min: 135, width: 205 },
  { id: "created", label: "Created", min: 112, width: 185 },
] as const;

export type ColumnID = typeof columns[number]["id"];
export type Pin = "left" | "right";
export type Direction = "asc" | "desc";

export type ColumnLayout = {
  hidden: ColumnID[];
  pins: Partial<Record<ColumnID, Pin>>;
  widths: Partial<Record<ColumnID, number>>;
};

export const defaultLayout: ColumnLayout = { hidden: [], pins: {}, widths: {} };
export const maxColumnWidth = 420;

const storageKey = "tibuild.devbuild.columns";

export function loadColumnLayout(): ColumnLayout {
  try {
    const saved = JSON.parse(window.localStorage.getItem(storageKey) ?? "null") as Partial<ColumnLayout> | null;
    const layout: ColumnLayout = { hidden: [], pins: {}, widths: {} };
    for (const { id, min } of columns) {
      if (id !== "build" && Array.isArray(saved?.hidden) && saved.hidden.includes(id)) layout.hidden.push(id);
      const pin = saved?.pins?.[id];
      if (pin === "left" || pin === "right") layout.pins[id] = pin;
      const width = saved?.widths?.[id];
      if (typeof width === "number" && Number.isFinite(width) && width >= min && width <= maxColumnWidth) {
        layout.widths[id] = width;
      }
    }
    return layout;
  } catch {
    return defaultLayout;
  }
}

export function saveColumnLayout(layout: ColumnLayout) {
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(layout));
  } catch {
    // Column controls still work in the current view when browser storage is unavailable.
  }
}
