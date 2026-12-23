import { githubEnabled } from "../../github/access";
import { gsaEnabled } from "../../gsa/access";
import ExpandMoreRounded from "@mui/icons-material/ExpandMoreRounded";
import LogoutRounded from "@mui/icons-material/LogoutRounded";
import { Avatar, Button, Divider, ListItemIcon, ListSubheader, Menu, MenuItem, Skeleton } from "@mui/material";
import { useState } from "react";
import { expireSession } from "../../../shared/api/session";
import { sharedDelivery } from "../../delivery/api";
import { useAccount, useAccountDisplayName } from "./useAccount";

const sessionApps = ["EE Portal", "TiBuild", sharedDelivery && "Delivery Approval",
  gsaEnabled && "GSA", githubEnabled && "GitHub policy"].filter(Boolean);
const logoutLabel = "Sign out of " + sessionApps.slice(0, -1).join(", ") + " and " + sessionApps[sessionApps.length-1];

export function AccountMenu() {
  const profile = useAccount();
  const { name, loading } = useAccountDisplayName(profile.isSuccess ? profile.data : undefined);
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);

  if (profile.isPending || loading) return <Skeleton className="app-account" variant="rounded" width={112} height={30} />;
  if (!profile.isSuccess) {
    return <>
      <Button className="app-account" size="small" onClick={() => void profile.refetch()}>Retry account</Button>
      <PortalLogout />
    </>;
  }

  const { email } = profile.data;
  const initials = name ? name.split(/\s+/).slice(0, 2).map((part) => [...part][0]).join("") : [...email][0];
  return (
    <>
      <Button
        id="account-button"
        className="app-account"
        aria-label={`Account: ${name || email}`}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        aria-controls={anchor ? "account-menu" : undefined}
        onClick={(event) => setAnchor(event.currentTarget)}
        endIcon={<ExpandMoreRounded aria-hidden="true" />}
        color="inherit"
      >
        <Avatar className="account-avatar" aria-hidden="true">{initials.toLocaleUpperCase()}</Avatar>
        <span className="account-label">{name || email}</span>
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ list: { id: "account-menu", "aria-labelledby": "account-button" } }}
      >
        <ListSubheader className="account-profile" disableSticky>
          <Avatar className="account-avatar" aria-hidden="true">{initials.toLocaleUpperCase()}</Avatar>
          <div>{name && <strong>{name}</strong>}<span>{email}</span></div>
        </ListSubheader>
        <Divider component="li" />
        <MenuItem component="a" href="/web/logout" onClick={() => expireSession(true)}>
          <ListItemIcon><LogoutRounded fontSize="small" /></ListItemIcon>
          {logoutLabel}
        </MenuItem>
      </Menu>
    </>
  );
}

export function PortalLogout() {
  return <Button href="/web/logout" onClick={() => expireSession(true)}>{logoutLabel}</Button>;
}
