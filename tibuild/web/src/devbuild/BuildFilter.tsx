import FilterAltOutlined from "@mui/icons-material/FilterAltOutlined";
import SearchRounded from "@mui/icons-material/SearchRounded";
import { Button, FormControlLabel, IconButton, InputAdornment, Popover, Radio, RadioGroup, TextField } from "@mui/material";
import { useId, useState, type FormEvent } from "react";

type FilterProps = {
  label: string;
  value: string;
  disabled?: boolean;
  onChange: (value: string) => void;
} & (
  | { options: readonly { value: string; label: string }[]; anyLabel: string }
  | { options?: undefined; anyLabel?: undefined }
);

export function BuildFilter(props: FilterProps) {
  const [anchor, setAnchor] = useState<HTMLButtonElement | null>(null);
  const id = useId();
  const title = `Filter by ${props.label}`;

  function apply(value: string) {
    setAnchor(null);
    if (value !== props.value) props.onChange(value);
  }

  return (
    <>
      <IconButton
        size="small"
        color={props.value || anchor ? "primary" : "default"}
        className={props.value || anchor ? "active-build-control" : undefined}
        aria-label={props.value ? `${title} (active)` : title}
        aria-haspopup="dialog"
        aria-expanded={Boolean(anchor)}
        aria-controls={anchor ? id : undefined}
        title={title}
        disabled={props.disabled}
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        <FilterAltOutlined fontSize="small" />
      </IconButton>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        onClose={() => setAnchor(null)}
        slotProps={{ paper: { id, role: "dialog", "aria-label": title, className: "build-filter-popover" } }}
      >
        <div className="build-filter-title">{title}</div>
        {props.options ? (
          <FilterOptions options={props.options} anyLabel={props.anyLabel} value={props.value} onChange={apply} />
        ) : (
          <form onSubmit={(event: FormEvent<HTMLFormElement>) => {
            event.preventDefault();
            apply(String(new FormData(event.currentTarget).get("creator") ?? "").trim());
          }}>
            <TextField name="creator" autoFocus defaultValue={props.value} label="Creator email" placeholder="name@example.com" size="small" fullWidth />
            <div className="build-filter-actions">
              <Button type="button" onClick={() => apply("")}>Clear</Button>
              <Button type="submit" variant="contained">Apply</Button>
            </div>
          </form>
        )}
      </Popover>
    </>
  );
}

function FilterOptions({ options, anyLabel, value, onChange }: {
  options: readonly { value: string; label: string }[];
  anyLabel: string;
  value: string;
  onChange: (value: string) => void;
}) {
  const [search, setSearch] = useState("");
  const term = search.trim().toLowerCase();
  const matches = options.filter((option) => option.label.toLowerCase().includes(term) || option.value.toLowerCase().includes(term));
  return (
    <>
      <TextField
        autoFocus
        value={search}
        onChange={(event) => setSearch(event.target.value)}
        placeholder="Search options"
        size="small"
        fullWidth
        slotProps={{
          htmlInput: { "aria-label": "Search options" },
          input: { startAdornment: <InputAdornment position="start"><SearchRounded fontSize="small" /></InputAdornment> },
        }}
      />
      <RadioGroup aria-label="Filter options" className="build-filter-options" value={value} onChange={(_, next) => onChange(next)}>
        <FormControlLabel value="" control={<Radio size="small" onClick={() => { if (value === "") onChange(""); }} />} label={anyLabel} />
        {matches.map((option) => (
          <FormControlLabel key={option.value} value={option.value} control={
            <Radio size="small" onClick={() => { if (value === option.value) onChange(option.value); }} />
          } label={option.label} />
        ))}
        {matches.length === 0 && <span className="muted">No matching options</span>}
      </RadioGroup>
    </>
  );
}
