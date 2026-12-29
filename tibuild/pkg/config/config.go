package config

import (
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/authz"
)

type Service struct {
	Store           Store           `yaml:"store" json:"store"`
	Github          Github          `yaml:"github" json:"github"`
	Tekton          Tekton          `yaml:"tekton" json:"tekton"`
	Lark            Lark            `yaml:"lark" json:"lark"`
	IdentityHeaders IdentityHeaders `yaml:"identity_headers,omitempty" json:"identity_headers,omitempty"`

	// ProductRepoMap is the legacy fallback for DevBuild.Products.
	ProductRepoMap map[string]string `yaml:"product_repo_map" json:"product_repo_map"`
	// ImageMirrorURLMap is the legacy fallback for DevBuild.ImageMirrorURLMap.
	ImageMirrorURLMap map[string]string `yaml:"image_mirror_url_map" json:"image_mirror_url_map"`
	// ImageSync holds the image sync (copy) service configuration.
	ImageSync ImageSync `yaml:"image_sync" json:"image_sync"`
	// Worker holds the background task executor configuration.
	Worker Worker `yaml:"worker,omitempty" json:"worker,omitempty"`
	// Publish holds the publication planning configuration.
	Publish Publish `yaml:"publish,omitempty" json:"publish,omitempty"`
	// DevBuild holds the devbuild request policy.
	DevBuild DevBuild `yaml:"devbuild,omitempty" json:"devbuild,omitempty"`
	// Tidbcloud holds the TiDB Cloud ops and TCMS integration configuration.
	Tidbcloud Tidbcloud `yaml:"tidbcloud,omitempty" json:"tidbcloud,omitempty"`
	// Hotfix configures the hot-fix tag endpoints.
	Hotfix Hotfix `yaml:"hotfix,omitempty" json:"hotfix,omitempty"`
	// Identity configures how a request gets a principal.
	Identity Identity `yaml:"identity,omitempty" json:"identity,omitempty"`
	// Authorization configures whether mutations are authorized.
	Authorization Authorization `yaml:"authorization,omitempty" json:"authorization,omitempty"`
}

// Hotfix configures the hot-fix tag endpoints.
type Hotfix struct {
	// GithubRepoAllowlist lists the repositories a hot-fix git tag may be
	// created in, as "<owner>/<repo>" or "<owner>/*"; matching is
	// case-insensitive.
	//
	// A tag is a write into a repository consumers release from, and the
	// repository comes from the request, so an unset list denies every
	// repository rather than allowing any. Hot-reloadable.
	GithubRepoAllowlist []string `yaml:"github_repo_allowlist,omitempty" json:"github_repo_allowlist,omitempty"`
}

// Identity configures how the service derives a principal from a request.
//
// Authentication is the Gateway's job. What the service has to decide is
// whether it may believe the X-User-* headers. It may not until the Gateway
// strips client values and injects verified claims, so TrustedHeaders stays
// false by default and the service uses ServiceIdentity for requests that carry
// no trusted user.
type Identity struct {
	// TrustedHeaders accepts the identity headers as a principal. Turn this on
	// only once nothing but the Gateway can reach the service and it writes
	// those headers from claims it verified; otherwise any pod can choose which
	// colleague it claims to be.
	TrustedHeaders bool `yaml:"trusted_headers,omitempty" json:"trusted_headers,omitempty"`
	// ServiceIdentity is the principal used when no trusted user is present.
	// It keeps automation working without letting a caller impersonate a
	// person, and it is what a build's createdBy becomes until trusted headers
	// are available.
	ServiceIdentity string `yaml:"service_identity,omitempty" json:"service_identity,omitempty"`
	// ServiceName is the display name recorded alongside ServiceIdentity.
	ServiceName string `yaml:"service_name,omitempty" json:"service_name,omitempty"`
	// Credentials authenticates signed tokens without trusting identity headers.
	// When configured, a request that carries neither a valid token nor
	// (optionally) trusted headers has no principal, and mutations are denied.
	Credentials Credentials `yaml:"credentials,omitempty" json:"credentials,omitempty"`
}

// Credentials configures the service's ID token and TokenReview verifiers.
type Credentials struct {
	// OIDC verifies Google ID tokens on the machine and browser routes.
	OIDC OIDCCredential `yaml:"oidc,omitempty" json:"oidc,omitempty"`
	// ServiceAccount verifies a pod's own token, which is how an in-cluster
	// caller proves itself when it never passes through the Gateway.
	ServiceAccount ServiceAccountCredential `yaml:"service_account,omitempty" json:"service_account,omitempty"`
}

// OIDCCredential configures ID token verification.
type OIDCCredential struct {
	// Issuer is the "iss" claim to expect, and the discovery document to read
	// the keys from. Example: https://accounts.google.com.
	Issuer string `yaml:"issuer,omitempty" json:"issuer,omitempty"`
	// Audiences are the accepted "aud" values for machine bearer tokens.
	Audiences []string `yaml:"audiences,omitempty" json:"audiences,omitempty"`
	// BrowserClientID is the audience of the forwarded browser ID token.
	// Omit it to disable browser identity verification.
	BrowserClientID string `yaml:"browser_client_id,omitempty" json:"browser_client_id,omitempty"`
}

// ServiceAccountCredential configures TokenReview.
type ServiceAccountCredential struct {
	// Enabled turns on TokenReview. Requires the pod's service account to be
	// allowed to create tokenreviews.authentication.k8s.io.
	Enabled bool `yaml:"enabled,omitempty" json:"enabled,omitempty"`
	// Audiences are the audiences to request, for bound tokens. Empty accepts
	// the token's own audience, which is what an unbound token needs.
	Audiences []string `yaml:"audiences,omitempty" json:"audiences,omitempty"`
}

// Authorization configures whether mutations are authorized.
type Authorization struct {
	// Mode is "off", "observe" or "enforce". Observe records what would be
	// denied and lets the request through; enforce denies it. The rollout is
	// observe in the cluster, then enforce.
	//
	// An unset mode is read as "enforce": a deployment that does not say what
	// it wants must not allow every mutation. Write "off" to get the legacy
	// behaviour on purpose. Any other value fails validation, so a typo such as
	// "enforcing" refuses the configuration revision instead of silently
	// degrading to a weaker mode.
	Mode string `yaml:"mode,omitempty" json:"mode,omitempty"`
	// AllowPrincipals lists who may mutate: exact email addresses or
	// "*@domain" patterns. An empty list allows nobody, so the check is
	// fail-closed.
	AllowPrincipals []string `yaml:"allow_principals,omitempty" json:"allow_principals,omitempty"`
	// AllowRoutes restricts verified service accounts to exact mutation patterns.
	// A scoped account takes precedence over any broad AllowPrincipals match.
	AllowRoutes map[string][]string `yaml:"allow_routes,omitempty" json:"allow_routes,omitempty"`
}

// Validate refuses an authorization block that cannot be enforced.
//
// It runs on every revision the configuration watcher loads, so a bad value
// keeps the last known-good snapshot serving instead of weakening the running
// policy. An unset mode is accepted (and means enforce); the failure this
// guards against is a value the service cannot read, which used to fall through
// to "allow every mutation".
func (a Authorization) Validate() error {
	if _, err := authz.ParseMode(a.Mode); err != nil && !errors.Is(err, authz.ErrModeUnset) {
		return fmt.Errorf("authorization.mode: %w", err)
	}
	for i, pattern := range a.AllowPrincipals {
		trimmed := strings.TrimSpace(pattern)
		if trimmed == "" {
			return fmt.Errorf("authorization.allow_principals[%d] is blank", i)
		}
		if strings.Trim(trimmed, "*") == "" {
			return fmt.Errorf("authorization.allow_principals[%d] = %q matches every principal; list the addresses, or scope a pattern such as \"*@pingcap.com\"", i, pattern)
		}
	}
	for account, routes := range a.AllowRoutes {
		parts := strings.Split(account, ":")
		if len(parts) != 3 || parts[0] != "serviceaccount" || parts[1] == "" || parts[2] == "" ||
			strings.ToLower(account) != account || strings.ContainsAny(account, " *\t\r\n") || len(routes) == 0 {
			return fmt.Errorf("authorization.allow_routes: invalid service account or empty routes for %q", account)
		}
		for _, route := range routes {
			method, path, _ := strings.Cut(route, " ")
			if (method != "POST" && method != "PUT" && method != "PATCH" && method != "DELETE") ||
				!strings.HasPrefix(path, "/api/v2/") || strings.ContainsAny(path, " *?#{}%\t\r\n") {
				return fmt.Errorf("authorization.allow_routes: expected exact mutation route, got %q", route)
			}
		}
	}
	return nil
}

// DevBuild configures the devbuild request policy.
type DevBuild struct {
	// Products declares repositories and edition support for builds. Hot-reloadable.
	Products map[string]DevBuildProduct `yaml:"products,omitempty" json:"products,omitempty"`
	// ImageMirrorURLMap maps image URL prefixes to internal mirror prefixes.
	ImageMirrorURLMap map[string]string `yaml:"image_mirror_url_map,omitempty" json:"image_mirror_url_map,omitempty"`

	// DeliveryApprovalURL is the form URL for requesting binary downloads.
	// An empty value hides approval links on build details.
	DeliveryApprovalURL string `yaml:"delivery_approval_url,omitempty" json:"delivery_approval_url,omitempty"`
	// BuilderImageAllowedRepositories lists the repository namespaces a caller
	// may name in a devbuild's builderImg, for example "ghcr.io/pingcap-qe" or
	// "us-docker.pkg.dev/pingcap-testing-account". Only the repository part is
	// matched: tags and digests are not restricted. A trailing slash is
	// optional and matching is case-insensitive.
	//
	// The check is fail-closed: an empty list (the default) rejects every
	// caller-supplied builderImg, so only the image the artifacts config pins
	// for the component is used. Listing a namespace enables overrides inside
	// it. Hot-reloadable: changes take effect without a restart.
	BuilderImageAllowedRepositories []string `yaml:"builder_image_allowed_repositories,omitempty" json:"builder_image_allowed_repositories,omitempty"`

	// GithubRepoAllowlist is the legacy repository policy for products with a
	// single repo or the top-level product_repo_map. Products with an ordered
	// repositories list use their scoped policy. Legacy entries are "<owner>/<repo>"
	// or "<owner>/*" and match case-insensitively.
	//
	// A non-empty list is fail-closed: an explicit repository that is not
	// listed is rejected. The list must also cover every value of
	// product_repo_map, because the product default is used without going
	// through the lookup.
	//
	// Empty (the default) means only an explicit value equal to the product
	// default repository is accepted; every other explicit repository is
	// rejected. Hot-reloadable: changes take effect without a restart.
	GithubRepoAllowlist []string `yaml:"github_repo_allowlist,omitempty" json:"github_repo_allowlist,omitempty"`
}

// Tidbcloud configures the TiDB Cloud ops and TCMS integrations.
type Tidbcloud struct {
	// KernelImageAllowedRepositories lists the repositories a kernel-image sync
	// may name, as "host/path" with an optional "/*" suffix (for example
	// "hub.pingcap.net/pingcap/*"). The ops platform pulls whatever repository
	// it is given, so an unset list rejects every sync rather than allowing any
	// registry. Hot-reloadable.
	KernelImageAllowedRepositories []string `yaml:"kernel_image_allowed_repositories,omitempty" json:"kernel_image_allowed_repositories,omitempty"`

	// OpsConfigFile points at the ops platform config (stages, API keys and
	// the component catalogue). The file is mounted from a Secret, so the
	// keys never appear in this document.
	OpsConfigFile string `yaml:"ops_config_file,omitempty" json:"ops_config_file,omitempty"`
	// TestPlatformsConfigFile points at the TCMS config (base URL and token).
	TestPlatformsConfigFile string `yaml:"testplatforms_config_file,omitempty" json:"testplatforms_config_file,omitempty"`
}

// Enabled reports whether the tidbcloud integration has any config to load.
func (t Tidbcloud) Enabled() bool {
	return t.OpsConfigFile != "" || t.TestPlatformsConfigFile != ""
}

// IdentityHeaders configures the trusted ingress headers consumed by TiBuild.
// Empty values fall back to X-User-Id, X-User-Email and X-User-Name.
type IdentityHeaders struct {
	UserID    string `yaml:"user_id,omitempty" json:"user_id,omitempty"`
	UserEmail string `yaml:"user_email,omitempty" json:"user_email,omitempty"`
	UserName  string `yaml:"user_name,omitempty" json:"user_name,omitempty"`
}

// ImageSync configures the image sync (copy) service.
// SourceRegx and TargetRegx are the validation regexes for the source and
// target image references of a sync request. An empty value disables
// validation for the corresponding field.
type ImageSync struct {
	SourceRegx string `yaml:"source_regx,omitempty" json:"source_regx,omitempty"`
	TargetRegx string `yaml:"target_regx,omitempty" json:"target_regx,omitempty"`
	// PollingRate is the worker polling interval (e.g. "10s"). Defaults to 10s.
	PollingRate string `yaml:"polling_rate,omitempty" json:"polling_rate,omitempty"`
}

// Publish configures the publication planner and its executor.
type Publish struct {
	// DeliveryConfigPath is the delivery rules file (packages/delivery.yaml in
	// PingCAP-QE/artifacts), mounted by the deployment. The rules are reloaded
	// when the file changes, so a Flux sync takes effect without a restart.
	DeliveryConfigPath string `yaml:"delivery_config_path,omitempty" json:"delivery_config_path,omitempty"`
	// OCISourceAllowedHosts is the registry-host allowlist for a TiUP publish
	// source that is an OCI reference (`artifact_url` of
	// POST /publish/tiup/publish-request).
	//
	// Pinning a tag or digest fixes *what* is published, not *where it is read
	// from*: the worker pulls the artifact with its own registry credentials, so
	// an unvalidated host is a fetch primitive against any registry the process
	// can reach. The list therefore fails closed — unset rejects every OCI
	// source.
	//
	// Entries are registry hosts ("hub.pingcap.net"); a leading "*." also allows
	// subdomains. Matching is case-insensitive.
	OCISourceAllowedHosts []string `yaml:"oci_source_allowed_hosts,omitempty" json:"oci_source_allowed_hosts,omitempty"`

	// Targets restricts which publish targets this worker claims, for example
	// ["gcr.io", "docker.io"] in GCP and ["uhub.service.ucloud.cn"] in TKE.
	// Empty falls back to worker.targets.
	//
	// It is separate from worker.targets on purpose: worker.targets also shards
	// the image sync queue, and narrowing it to concentrate publication in a
	// region would silently re-shard image sync at the same time.
	Targets []string `yaml:"targets,omitempty" json:"targets,omitempty"`

	// TiUPMirrors maps a mirror name (staging, prod) to its base URL. A
	// publish worker only executes the steps whose target it is configured
	// for, so the URL is resolved at planning time and stored in the payload.
	TiUPMirrors map[string]string `yaml:"tiup_mirrors,omitempty" json:"tiup_mirrors,omitempty"`
	// TiUPBinary is the tiup executable used to publish (default "tiup").
	TiUPBinary string `yaml:"tiup_binary,omitempty" json:"tiup_binary,omitempty"`
	// TiUPDependencies seeds `publish_step.depends_on`: the key is the target
	// that must finish first, the value is the target that waits. The default
	// keeps the documented policy (staging waits for prod).
	TiUPDependencies map[string]string `yaml:"tiup_dependencies,omitempty" json:"tiup_dependencies,omitempty"`
	// HTTPSourceAllowedHosts is the hostname allowlist for an `http` publish
	// source (the `from.http.url` of a TiUP publish request).
	//
	// The publish worker downloads that URL and hands the bytes to
	// `tiup mirror publish`, and the mirror signing key is mounted in the
	// worker. An unrestricted URL is therefore both an SSRF primitive (fetch
	// any cluster-internal or metadata endpoint) and a supply-chain write
	// (publish arbitrary bytes to the mirror end users install from), so this
	// policy is fail-closed: an empty list rejects every `http` source.
	//
	// Entries are exact hostnames (`objects.githubusercontent.com`); a leading
	// `*.` also allows subdomains (`*.example.com`). Matching is
	// case-insensitive and ignores the port. The `oci` source is unaffected —
	// it already pins a tag or digest.
	HTTPSourceAllowedHosts []string `yaml:"http_source_allowed_hosts,omitempty" json:"http_source_allowed_hosts,omitempty"`
	// Nightly switches the listed targets from "publish every push" to
	// desired-state convergence (accumulate, publish only the newest per
	// window). It is off by default so a deployment cannot change nightly
	// semantics implicitly.
	Nightly NightlyPublish `yaml:"nightly,omitempty" json:"nightly,omitempty"`
}

// TiUPStageDependencies returns the `depends_on` seeding for TiUP plans: a nil
// map keeps the documented policy (staging waits for prod), while an explicit
// empty map runs the mirrors in parallel.
func (p Publish) TiUPStageDependencies() map[string]string {
	if p.TiUPDependencies == nil {
		return map[string]string{"tiup-prod": "tiup-staging"}
	}
	return p.TiUPDependencies
}

// PublicationTargets returns the targets the publish worker claims: the
// publish-specific list when set, else the worker-wide one.
func (p Publish) PublicationTargets(workerTargets []string) []string {
	if len(p.Targets) > 0 {
		return p.Targets
	}
	return workerTargets
}

// DeliveryConfigPathOrDefault returns the configured rules path, falling back to
// the path the deployment mounts by default.
func (p Publish) DeliveryConfigPathOrDefault() string {
	if p.DeliveryConfigPath != "" {
		return p.DeliveryConfigPath
	}
	return DefaultDeliveryConfigPath
}

// DefaultDeliveryConfigPath is where the deployment mounts delivery.yaml.
const DefaultDeliveryConfigPath = "/etc/delivery/delivery.yaml"

// Validate checks the configuration that is valid for every process. It is the
// validation the config watcher applies to every revision: a document that
// fails here never replaces the last-known-good snapshot.
//
// Process-specific checks stay in the binaries: the publish target catalogue
// (`ValidatePublishTargets`) reads delivery.yaml, and worker.targets is checked
// against the kind's own catalogue there.
func (s *Service) Validate() error {
	if err := s.Publish.Nightly.Validate(); err != nil {
		return err
	}
	if err := s.EffectiveDevBuild().Validate(); err != nil {
		return err
	}
	if err := s.Authorization.Validate(); err != nil {
		return err
	}
	return s.Worker.Validate(nil)
}

type Github struct {
	Token string `yaml:"token,omitempty" json:"token,omitempty"`
	// APIURL overrides the GitHub API base URL (for tests or GitHub Enterprise).
	// An empty value keeps the default https://api.github.com.
	APIURL string `yaml:"api_url,omitempty" json:"api_url,omitempty"`
	// BrokerURL enables repository-scoped tokens from the in-cluster broker.
	// The static token is used as a fallback when the broker denies a request.
	BrokerURL string `yaml:"broker_url,omitempty" json:"broker_url,omitempty"`
	// BrokerTokenFile is the caller ServiceAccount token mounted into the pod.
	BrokerTokenFile string `yaml:"broker_token_file,omitempty" json:"broker_token_file,omitempty"`
}

type Store struct {
	Driver string `yaml:"driver,omitempty" json:"driver,omitempty"`
	DSN    string `yaml:"dsn,omitempty" json:"dsn,omitempty"`

	// Connection-pool tuning. database/sql defaults keep idle connections
	// forever (ConnMaxLifetime=0), and TiDB Cloud's gateway closes idle
	// connections on its own. Reusing one of those stale connections fails
	// with "invalid connection"/"unexpected EOF", which surfaced as HTTP 500s
	// on delivery-by-rules. Rotate connections before the gateway does.
	// Durations use Go syntax (e.g. "3m"); empty or zero means use the default.
	MaxOpenConns    int    `yaml:"max_open_conns,omitempty" json:"max_open_conns,omitempty"`
	MaxIdleConns    int    `yaml:"max_idle_conns,omitempty" json:"max_idle_conns,omitempty"`
	ConnMaxLifetime string `yaml:"conn_max_lifetime,omitempty" json:"conn_max_lifetime,omitempty"`
	ConnMaxIdleTime string `yaml:"conn_max_idle_time,omitempty" json:"conn_max_idle_time,omitempty"`
}

const (
	DefaultMaxOpenConns    = 32
	DefaultMaxIdleConns    = 8
	DefaultConnMaxLifetime = 3 * time.Minute
	DefaultConnMaxIdleTime = time.Minute
)

type StorePoolSettings struct {
	MaxOpenConns    int
	MaxIdleConns    int
	ConnMaxLifetime time.Duration
	ConnMaxIdleTime time.Duration
}

// PoolSettings resolves the connection-pool knobs, falling back to safe
// defaults for unset values. A non-empty but malformed duration is an error
// so a typo fails loudly instead of silently disabling connection rotation.
func (s Store) PoolSettings() (StorePoolSettings, error) {
	out := StorePoolSettings{
		MaxOpenConns:    DefaultMaxOpenConns,
		MaxIdleConns:    DefaultMaxIdleConns,
		ConnMaxLifetime: DefaultConnMaxLifetime,
		ConnMaxIdleTime: DefaultConnMaxIdleTime,
	}
	if s.MaxOpenConns > 0 {
		out.MaxOpenConns = s.MaxOpenConns
	}
	if s.MaxIdleConns > 0 {
		out.MaxIdleConns = s.MaxIdleConns
	}
	if out.MaxIdleConns > out.MaxOpenConns {
		out.MaxIdleConns = out.MaxOpenConns
	}
	for _, field := range []struct {
		name  string
		value string
		dst   *time.Duration
	}{
		{"conn_max_lifetime", s.ConnMaxLifetime, &out.ConnMaxLifetime},
		{"conn_max_idle_time", s.ConnMaxIdleTime, &out.ConnMaxIdleTime},
	} {
		if field.value == "" {
			continue
		}
		d, err := time.ParseDuration(field.value)
		if err != nil {
			return out, fmt.Errorf("store.%s: %w", field.name, err)
		}
		if d > 0 {
			*field.dst = d
		}
	}
	return out, nil
}

type Tekton struct {
	CloudeventEndpoint string `yaml:"cloudevent_endpoint,omitempty" json:"cloudevent_endpoint,omitempty"`
	// CloudeventHmacSecret is the shared secret used to sign the body of the
	// CloudEvents sent to the Tekton EventListener (HMAC-SHA256, sent in the
	// GitHub-compatible `X-Hub-Signature-256` header). The listener's built-in
	// `github` interceptor verifies it with a `secretRef` pointing at the same
	// value, so a pod in the cluster cannot forge a devbuild event.
	//
	// The value comes from a Kubernetes Secret mounted by ee-ops; never commit
	// a real secret here. Empty disables signing and keeps the previous
	// unsigned behaviour (a one-time warning is logged).
	CloudeventHmacSecret string `yaml:"cloudevent_hmac_secret,omitempty" json:"cloudevent_hmac_secret,omitempty"`
	// APIURL is the Tekton Dashboard base URL used by server-side API calls
	// (for example the PipelineRun reconciler). It usually points at an
	// in-cluster Service and must not require browser/OIDC authentication.
	// An empty value falls back to ViewURL for backward compatibility.
	APIURL string `yaml:"api_url,omitempty" json:"api_url,omitempty"`
	// ViewURL is the Tekton Dashboard base URL used for user-facing pipeline
	// links. It may point at an externally exposed, OIDC-protected route.
	// An empty value falls back to APIURL for backward compatibility.
	ViewURL            string `yaml:"view_url,omitempty" json:"view_url,omitempty"`
	OciFileDownloadURL string `yaml:"oci_file_download_url,omitempty" json:"oci_file_download_url,omitempty"`
	ReconcilerInterval string `yaml:"reconciler_interval,omitempty" json:"reconciler_interval,omitempty"`
	ReconcilerSince    string `yaml:"reconciler_since,omitempty" json:"reconciler_since,omitempty"`
}

// APIBaseURL returns the base URL for server-side Tekton Dashboard API calls.
// It prefers api_url and falls back to view_url so existing deployments that
// only configure view_url keep working.
func (t Tekton) APIBaseURL() string {
	return strings.TrimRight(firstNonEmpty(t.APIURL, t.ViewURL), "/")
}

// ViewBaseURL returns the base URL for user-facing pipeline view links.
// It prefers view_url and falls back to api_url so deployments that only
// configure api_url still get links.
func (t Tekton) ViewBaseURL() string {
	return strings.TrimRight(firstNonEmpty(t.ViewURL, t.APIURL), "/")
}

func firstNonEmpty(values ...string) string {
	for _, value := range values {
		if value != "" {
			return value
		}
	}
	return ""
}

type Lark struct {
	// ImageSyncURL is the image sync form URL for cards and build details.
	ImageSyncURL string        `yaml:"image_sync_url,omitempty" json:"image_sync_url,omitempty"`
	Enabled      bool          `yaml:"enabled" json:"enabled"`
	AppID        string        `yaml:"app_id,omitempty" json:"app_id,omitempty"`
	AppSecret    string        `yaml:"app_secret,omitempty" json:"app_secret,omitempty"`
	Channels     []LarkChannel `yaml:"channels,omitempty" json:"channels,omitempty"`
}

// LarkChannel represents a Lark group chat to send notifications to.
//
// ChatID is the Lark chat ID (starts with "oc_"). To get it:
//   - Desktop: 右键群聊 → "复制 Chat ID" → 得到 "oc_xxxxxxxxxxxxx"
//   - API: curl -H "Authorization: Bearer <tenant_token>" \
//     "https://open.feishu.cn/open-apis/im/v1/chats?page_size=50"
//
// Example:
//
//	channels:
//	  - name: "devbuild-team"
//	    chat_id: "oc_2b1c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
//	  - name: "ci-alerts"
//	    chat_id: "oc_9a8b7c6d5e4f3g2h1i0j9k8l7m6n5o4"
type LarkChannel struct {
	Name   string `yaml:"name,omitempty" json:"name,omitempty"`
	ChatID string `yaml:"chat_id,omitempty" json:"chat_id,omitempty"`
}
