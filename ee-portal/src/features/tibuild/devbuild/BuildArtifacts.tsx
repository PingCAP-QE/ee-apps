import ExpandMoreRounded from "@mui/icons-material/ExpandMoreRounded";
import { Button, IconButton, SvgIcon, Tooltip } from "@mui/material";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { deliveryEnabled } from "../../../app/navigation";
import { targets } from "../../delivery/api";
import type { DevBuild } from "../api/devbuild";
import type { components } from "../api/schema";
import { CopyValue, ExternalLink } from "./BuildUI";
import { externalURL, isActiveBuild } from "./display";

// Keep TiBuild's priority order, even when a group has non-adjacent entries.
function groups<T>(items: T[], key: (item: T) => string) {
  const map = new Map<string, T[]>();
  for (const item of items) {
    const name = key(item);
    const group = map.get(name);
    if (group) group.push(item);
    else map.set(name, [item]);
  }
  return [...map];
}

function imageParts(reference: string) {
  const at = reference.lastIndexOf("@");
  if (at >= 0) return { name: reference.slice(0, at), tag: reference.slice(at) };
  const colon = reference.lastIndexOf(":");
  return colon > reference.lastIndexOf("/")
    ? { name: reference.slice(0, colon), tag: reference.slice(colon + 1) }
    : { name: reference, tag: "" };
}

function Repository({ name }: { name: string }) {
  const parts = name.split("/");
  const leaf = parts.pop();
  return (
    <>
      {parts.map((part, i) => <span className="artifact-path" key={i}>{part}/<wbr /></span>)}
      <strong>{leaf}</strong>
    </>
  );
}

function Summary({ label, count, unit }: { label: string; count: number; unit: string }) {
  return (
    <summary>
      <ExpandMoreRounded aria-hidden="true" fontSize="small" />
      <code>{label}</code>
      <small>{count} {unit}{count === 1 ? "" : "s"}</small>
    </summary>
  );
}

type Entry<T> = { platform?: string; tag?: string; name: string; item: T };

function ArtifactSection<T>({ title, unit, entries, action, render }: {
  title: string;
  unit: "repo" | "file";
  entries: Entry<T>[];
  action?: ReactNode;
  render: (name: string, items: T[]) => ReactNode;
}) {
  if (!entries.length) return null;
  return (
    <section className="artifact-section" aria-labelledby={unit + "-heading"}>
      <div className="pipeline-row">
        <h3 id={unit + "-heading"}>{title} <span aria-hidden="true">{entries.length}</span></h3>
        {action}
      </div>
      {groups(entries, e => e.platform ?? "").map(([platform, rows], i) => {
        const tags = groups(rows, e => e.tag ?? "");
        return (
          <details key={platform} open={i === 0}>
            <Summary label={platform || "Unknown platform"} count={tags.length} unit="tag" />
            {tags.map(([tag, tagged], j) => {
              const leaves = groups(tagged, e => e.name);
              return (
                <details key={tag} open={j === 0}>
                  <Summary label={tag || "Untagged"} count={leaves.length} unit={unit} />
                  <ul>
                    {leaves.map(([name, records]) => (
                      <li key={name}>{render(name, records.map(r => r.item))}</li>
                    ))}
                  </ul>
                </details>
              );
            })}
          </details>
        );
      })}
    </section>
  );
}

function BinaryRow({ name, file, showRepo }: {
  name: string;
  file: components["schemas"]["BinArtifact"];
  showRepo: boolean;
}) {
  const download = externalURL(file.url);
  const checksum = externalURL(file.sha256URL);
  const approval = externalURL(file.approvalURL);
  return (
    <div className="binary-row">
      <div className="binary-name">
        {showRepo && file.ociFile?.repo && <code className="artifact-path">{file.ociFile.repo}</code>}
        {download ? (
          <Tooltip describeChild title={`Download for PingCAP employees · ${name}`}>
            <a href={download} target="_blank" rel="noreferrer"><code>{name}</code></a>
          </Tooltip>
        ) : <code>{name}</code>}
      </div>
      {checksum && (
        <Tooltip describeChild title="Download the SHA256 checksum for this file">
          <IconButton component="a" href={checksum} target="_blank" rel="noreferrer"
            aria-label={`SHA256 for ${name}`} color="primary" size="small" sx={{ borderRadius: 1 }}>
            <span className="checksum-badge">SHA256</span>
          </IconButton>
        </Tooltip>
      )}
      {approval && (
        <Tooltip describeChild title="Request approval for a customer to download this file">
          <IconButton component="a" href={approval} target="_blank" rel="noreferrer"
            aria-label={`Request customer download for ${name}`} color="primary" size="small">
            <SvgIcon sx={{ fontSize: 22 }} viewBox="0 0 24 24">
              <path fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round"
                strokeLinejoin="round" d="M11 21H4V3h10l4 4v3M13 3v5h5M7 11h5M7 15h2M12 19v-2h2.8c.8-1.1-.9-2.1-.3-3.8.7-2 3.8-2 4.5 0 .6 1.7-1.1 2.7-.3 3.8h2.8v2zM12.5 21.5h8.5" />
            </SvgIcon>
          </IconButton>
        </Tooltip>
      )}
    </div>
  );
}

export function BuildArtifacts({ build }: { build: DevBuild }) {
  const { status, buildReport } = build.status;
  const { images = [], binaries = [] } = buildReport ?? {};
  return (
    <section className="detail-panel" aria-labelledby="artifacts-heading">
      <h2 id="artifacts-heading">Artifacts</h2>
      <ArtifactSection
        title="Container images" unit="repo"
        entries={images.map(item => ({ item, platform: item.platform, ...imageParts(item.url) }))}
        render={(repo, refs) => (
          <>
            <div className="artifact-image">
              <CopyValue value={refs[0].url} display={<Repository name={repo} />} label="image reference" />
              {refs.map((image, i) => (
                <ExternalLink key={i} href={image.syncURL} hint="Sync image to cloud registry for testing">[🧪] Sync image</ExternalLink>
              ))}
            </div>
            {refs.map((image, i) => image.internalURL && (
              <CopyValue key={i} value={image.internalURL} label="internal image reference" />
            ))}
          </>
        )}
      />
      <ArtifactSection
        title="Binary downloads" unit="file"
        entries={binaries.map(item => ({
          item, platform: item.platform, tag: item.ociFile?.tag,
          name: item.ociFile?.file || item.component || "Binary artifact",
        }))}
        action={deliveryEnabled && targets(build).length > 0 &&
          <Button component={Link} to={"/delivery/new?buildId="+build.id}>Request delivery</Button>}
        render={(name, files) => files.map((file, i) => (
          <BinaryRow key={i} name={name} file={file} showRepo={files.length > 1} />
        ))}
      />
      {!images.length && !binaries.length && (
        <p className="muted">{isActiveBuild(status) ? "Artifacts will appear when available." : "No artifacts available."}</p>
      )}
    </section>
  );
}
