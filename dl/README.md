# Download server

It provides download functions for:
- OCI artifact files
- GCS bucket objects

For opt-in, expiring anonymous OCI file links, see
[secure delivery setup and rollout](docs/delivery.md). Separate management and
public-only server modes preserve the default internal download endpoints.

## How to design

The Goa design lives in the [design](./design) package, one file per service:
[design.go](./design/design.go) holds the `oci` and `gcs` download services,
[shares.go](./design/shares.go) holds the `shares` delivery-grant management
service. Edit the matching file, then regenerate code:

```bash
go generate ./...
```

## How to run locally

```bash
go run ./cmd/server
```

## How to build container image

Build with Skaffold + Ko:

```bash
skaffold build
```

The build config (base image, entrypoint, platforms) is in [skaffold.yaml](./skaffold.yaml).

## Configuration

Three services each use a separate config file:

| Service | Flag | Default | Description |
|---------|------|---------|-------------|
| OCI | `--oci-config` | `oci.yaml` | OCI registry credentials |
| GCS | `--gcs-config` | _(none)_ | Optional, uses ADC by default |

For GCS, the config file is optional. If omitted, the GCS client uses Application Default Credentials (supports GKE Workload Identity, GCE default SA, or `GOOGLE_APPLICATION_CREDENTIALS` env var).

### Target allowlists

The download proxy only talks to explicitly allowlisted targets. An empty
allowlist denies every request.

| Flag | Description |
|------|-------------|
| `--oci-allowed-registries` | Comma-separated OCI registry hosts. IP literals, `localhost`, `*.svc`, `*.local` and cloud metadata hosts are always rejected. |
| `--gcs-allowed-buckets` | Comma-separated GCS bucket names. |
| `--gcs-allowed-prefixes` | Optional comma-separated object key prefixes. When set, keys outside every prefix are rejected. |

Example:

```sh
dl \
  --domain=0.0.0.0:80 \
  --oci-config=/etc/dl/oci.yaml \
  --oci-allowed-registries=us-docker.pkg.dev,hub.pingcap.net,hub-zot.pingcap.net \
  --gcs-allowed-buckets=hotfix-binaries
```

The OCI allowlist is checked before any DNS lookup or registry request. Rejected
targets return a generic 4xx response; upstream host names, TLS errors and
service-account identities are never included in the response body.

## Private Artifact Registry downloads

The OCI configuration accepts `artifact_registry_adc: true` to authenticate
`*-docker.pkg.dev` requests with short-lived Application Default Credentials.
In GKE, use the existing Pod Workload Identity and grant that identity reader
access only to the required Artifact Registry repository. No service-account
key or user token belongs in this file.

```yaml
artifact_registry_adc: true
```

Other configured registries continue using the existing `username`/`password`.
The option defaults to false and can be hot-reloaded. A failed or empty ADC token
is an error, without falling back to static credentials. This option does not
grant IAM access or change the Gateway login policy. Internal GSA downloads
require a reader grant for the internal dl identity; public delivery identities
should not receive that grant.
