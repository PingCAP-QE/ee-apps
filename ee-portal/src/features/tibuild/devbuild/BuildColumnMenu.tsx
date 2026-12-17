import ArrowDownwardRounded from "@mui/icons-material/ArrowDownwardRounded";
import ArrowUpwardRounded from "@mui/icons-material/ArrowUpwardRounded";
import ChevronRightRounded from "@mui/icons-material/ChevronRightRounded";
import { Checkbox, Dialog, DialogContent, DialogTitle, Divider, FormControlLabel, ListItemIcon, Menu, MenuItem } from "@mui/material";
import { useState } from "react";
import { columns, type ColumnID, type Direction, type Pin } from "./buildColumns";

type ColumnMenuProps = {
  anchor: HTMLButtonElement;
  column: typeof columns[number];
  direction: Direction;
  pin?: Pin;
  onClose: () => void;
  onSort: (direction: Direction) => void;
  onPin: (pin?: Pin) => void;
  onAutosize: (column?: ColumnID) => void;
  onChoose: () => void;
  onReset: () => void;
};

export function BuildColumnMenu({ anchor, column, direction, pin, onClose, onSort, onPin, onAutosize, onChoose, onReset }: ColumnMenuProps) {
  const [pickingPin, setPickingPin] = useState(false);

  function run(action: () => void) {
    onClose();
    action();
  }

  return (
    <Menu
      key={String(pickingPin)}
      open
      anchorEl={anchor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{
        list: { dense: true, "aria-label": pickingPin ? `Pin ${column.label}` : `${column.label} column actions` },
        paper: { className: "build-column-menu" },
      }}
    >
      {pickingPin ? [
        <MenuItem key="back" onClick={() => setPickingPin(false)}>Back to column actions</MenuItem>,
        <Divider key="pin-divider" />,
        ...(["left", "right", undefined] as const).map((side) => (
          <MenuItem key={side ?? "none"} role="menuitemradio" selected={pin === side} aria-checked={pin === side} onClick={() => run(() => onPin(side))}>
            {side ? `Pin ${side}` : "Unpin column"}
          </MenuItem>
        )),
      ] : [
        ...(column.id === "created" ? [
          <MenuItem key="asc" role="menuitemradio" selected={direction === "asc"} aria-checked={direction === "asc"} onClick={() => run(() => onSort("asc"))}>
            <ListItemIcon><ArrowUpwardRounded fontSize="small" /></ListItemIcon>Sort ascending
          </MenuItem>,
          <MenuItem key="desc" role="menuitemradio" selected={direction === "desc"} aria-checked={direction === "desc"} onClick={() => run(() => onSort("desc"))}>
            <ListItemIcon><ArrowDownwardRounded fontSize="small" /></ListItemIcon>Sort descending
          </MenuItem>,
          <Divider key="sort-divider" />,
        ] : []),
        <MenuItem key="pin" onClick={() => setPickingPin(true)}>Pin column<ChevronRightRounded fontSize="small" sx={{ ml: "auto" }} /></MenuItem>,
        <Divider key="layout-divider" />,
        <MenuItem key="autosize" onClick={() => run(() => onAutosize(column.id))}>Autosize this column</MenuItem>,
        <MenuItem key="autosize-all" onClick={() => run(() => onAutosize())}>Autosize all columns</MenuItem>,
        <Divider key="appearance-divider" />,
        <MenuItem key="choose" onClick={() => run(onChoose)}>Choose columns</MenuItem>,
        <MenuItem key="reset" onClick={() => run(onReset)}>Reset columns</MenuItem>,
      ]}
    </Menu>
  );
}

export function BuildColumnChooser({ open, hidden, onChange, onClose }: {
  open: boolean;
  hidden: readonly ColumnID[];
  onChange: (id: ColumnID) => void;
  onClose: () => void;
}) {
  return (
    <Dialog open={open} onClose={onClose} aria-labelledby="build-column-chooser-title">
      <DialogTitle id="build-column-chooser-title">Choose columns</DialogTitle>
      <DialogContent className="build-column-chooser">
        {columns.map(({ id, label }) => (
          <FormControlLabel key={id} label={label} control={
            <Checkbox checked={!hidden.includes(id)} disabled={id === "build"} onChange={() => onChange(id)} />
          } />
        ))}
      </DialogContent>
    </Dialog>
  );
}
