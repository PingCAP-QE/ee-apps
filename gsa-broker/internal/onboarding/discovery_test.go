package onboarding

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type discoveryHub struct {
	fakeGitHub
	state                   string
	noFork                  bool
	repoErr, prErr, listErr error
	pulls                   []Pull
	emptyList               bool
	calls                   int
	now                     time.Time
}

func (h *discoveryHub) Drafts(context.Context, string) ([]Advisory, error) {
	h.calls++
	if h.emptyList || h.listErr != nil {
		return nil, h.listErr
	}
	a := Advisory{GHSA: h.hub.r.GHSA, State: "draft"}
	return []Advisory{a, a}, nil
}
func (h *discoveryHub) Advisory(ctx context.Context, r Registration) (Advisory, error) {
	a, err := h.fakeGitHub.Advisory(ctx, r)
	a.State = h.state
	if h.noFork {
		a.Fork = nil
	}
	return a, err
}
func (h *discoveryHub) Repo(ctx context.Context, name string) (Repository, error) {
	if name != h.hub.r.Upstream && h.repoErr != nil {
		return Repository{}, h.repoErr
	}
	return h.fakeGitHub.Repo(ctx, name)
}
func (h *discoveryHub) Pulls(context.Context, string) ([]Pull, error) { return h.pulls, h.prErr }
func automaticFixture(t *testing.T) (*Controller, *discoveryHub) {
	t.Helper()
	c, h := fixture(t)
	c.Config.Registrations = nil
	c.Config.Discovery = []DiscoveryPolicy{{Upstream: h.r.Upstream, UpstreamID: 10, Owner: "security-team", Revision: "r1", LeaseSeconds: 3600, RenewBefore: 600}}
	var pr Pull
	pr.Number = 1
	pr.State = "open"
	pr.Head.SHA = strings.Repeat("a", 40)
	pr.Base.Repo = &Repository{ID: h.r.ForkID, FullName: h.r.Fork, Private: true}
	pr.Head.Repo = pr.Base.Repo
	pr.Base.Ref = "release-1"
	d := &discoveryHub{fakeGitHub: fakeGitHub{"admin", h}, state: "draft", pulls: []Pull{pr}, now: testNow}
	c.Admin = d
	c.Now = func() time.Time { return d.now }
	return c, d
}
func cycle(t *testing.T, c *Controller, h *discoveryHub) *Observation {
	t.Helper()
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	o := c.Store.Catalog[h.hub.r.Scope()]
	if o == nil {
		t.Fatal("discovery missing")
	}
	return o
}
func active(t *testing.T, c *Controller, h *discoveryHub) *Record {
	t.Helper()
	cycle(t, c, h)
	o := cycle(t, c, h)
	rec := c.Store.Records[o.OperationID]
	if o.Status != "active" || rec == nil || rec.State != AccessReady {
		t.Fatalf("not active: %s", o.Status)
	}
	return rec
}
func restart(t *testing.T, c *Controller) {
	t.Helper()
	dir := c.Store.dir
	c.Store.Close()
	s, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	c.Store = s
	t.Cleanup(func() { s.Close() })
}

func TestDiscoveryWaitsForReadableOpenPRThenRenewsAcrossRestart(t *testing.T) {
	c, h := automaticFixture(t)
	h.noFork = true
	if o := cycle(t, c, h); o.Status != "waiting_fork" {
		t.Fatal(o.Status)
	}
	h.noFork = false
	h.prErr = &APIError{Status: 403}
	if c.ReconcileAll(context.Background()) == nil || c.Store.Catalog[h.hub.r.Scope()].Status != "blocked_discovery_access" {
		t.Fatal("discovery denial hidden")
	}
	h.prErr = nil
	h.pulls[0].Head.Repo = &Repository{ID: 100}
	if o := cycle(t, c, h); o.Status != "waiting_pr" || len(h.hub.writes) > 0 {
		t.Fatal("foreign PR head triggered grant")
	}
	h.pulls[0].Head.Repo = h.pulls[0].Base.Repo
	h.pulls[0].State = "closed"
	if o := cycle(t, c, h); o.Status != "waiting_pr" || len(h.hub.writes) != 0 {
		t.Fatal("granted before eligible PR")
	}
	h.pulls[0].State = "open"
	rec := active(t, c, h)
	if len(c.Store.Records) != 1 || len(h.hub.writes) != 1 || h.hub.accepts != 1 {
		t.Fatal("duplicate registration or grant")
	}
	original := rec.Registration
	restart(t, c)
	h.now = h.now.Add(51 * time.Minute)
	h.pulls[0].State = "closed"
	h.pulls[0].Head.SHA = strings.Repeat("b", 40)
	h.emptyList = true
	o := cycle(t, c, h)
	rec = c.Store.Records[o.OperationID]
	if rec.Fingerprint != original.Fingerprint() || rec.Lease.ExpiresAt != h.now.Add(time.Hour) || rec.Lease.RenewedAt != h.now || len(h.hub.writes) != 1 {
		t.Fatal("renewal mutated original grant or did not renew")
	}
	if len(o.Pulls) != 1 || o.Pulls[0].State != "closed" || o.Pulls[0].Head != h.pulls[0].Head.SHA {
		t.Fatal("stale PR catalog")
	}
	restart(t, c)
	h.now = h.now.Add(10 * time.Minute)
	if _, ok := c.Store.ResolveSource(c.Config, original.Fork, h.now); !ok {
		t.Fatal("renewed lease did not outlive original deadline")
	}
	if _, ok := c.Store.ResolveSource(c.Config, original.Fork, h.now.Add(time.Hour)); ok {
		t.Fatal("expired lease issued")
	}
	if _, ok := c.Store.ResolveSource(Config{}, original.Fork, h.now); ok {
		t.Fatal("removed policy issued")
	}
}

func TestDiscoveryPullRepositoryBinding(t *testing.T) {
	c, h := automaticFixture(t)
	pr := &h.pulls[0]
	pr.Base.Repo = &Repository{ID: 99}
	if c.ReconcileAll(context.Background()) == nil || len(h.hub.writes) != 0 {
		t.Fatal("unrelated base accepted")
	}
	pr.Base.Repo = &Repository{ID: h.hub.r.UpstreamID, FullName: h.hub.r.Upstream}
	head := pr.Head.Repo
	pr.Head.Repo = pr.Base.Repo
	if o := cycle(t, c, h); o.Status != "waiting_pr" || len(h.hub.writes) != 0 {
		t.Fatal("upstream head triggered onboarding")
	}
	pr.Head.Repo = head
	active(t, c, h)
}

func TestRestoreUpgradedDiscoveryLedgerInNewDirectory(t *testing.T) {
	c, h := automaticFixture(t)
	// Start with a legacy, manually revoked operation in a different scope.
	legacy := registration()
	legacy.GHSA = "GHSA-dddd-eeee-ffff"
	legacy.ForkID = 30
	legacy.Fork = "owner/previous-fork"
	c.Store.Records[legacy.OperationID] = &Record{Registration: legacy, Fingerprint: legacy.Fingerprint(), BotID: 2, State: Revoked}
	if err := c.Store.Save(); err != nil {
		t.Fatal(err)
	}
	restart(t, c)
	if c.Store.Catalog != nil {
		t.Fatal("expected legacy format")
	}
	rec := active(t, c, h)
	h.now = h.now.Add(51 * time.Minute)
	cycle(t, c, h)
	if rec.Lease.RenewedAt.IsZero() {
		t.Fatal("expected renewal before migration")
	}

	// Quiesce the writer and restore only the last committed snapshot.
	c.Store.Close()
	data, err := os.ReadFile(filepath.Join(c.Store.dir, "ledger.json"))
	if err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(t.TempDir(), "restored")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "ledger.json"), data, 0600); err != nil {
		t.Fatal(err)
	}
	restored, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer restored.Close()
	c.Store = restored
	old := restored.Records[legacy.OperationID]
	if restored.Version != 2 || old == nil || old.State != Revoked || old.Fingerprint != legacy.Fingerprint() {
		t.Fatal("lost manual withdrawal")
	}
	if got := restored.Records[rec.Registration.OperationID]; got == nil || !got.ManagedGrant || got.deadline() != rec.deadline() || len(got.Events) != len(rec.Events) {
		t.Fatal("lost ownership, lease or audit history")
	}
	o := cycle(t, c, h)
	if o.OperationID != rec.Registration.OperationID || o.Status != "active" || len(h.hub.writes) != 1 || h.hub.accepts != 1 {
		t.Fatal("restore repeated onboarding or changed operation")
	}
}

func TestDiscoveryTerminalCleanupAndRetry(t *testing.T) {
	for _, state := range []string{"published", "closed"} {
		t.Run(state, func(t *testing.T) {
			c, h := automaticFixture(t)
			rec := active(t, c, h)
			h.emptyList = true
			h.state = state
			h.noFork = true
			h.hub.failRemove = true
			if c.ReconcileAll(context.Background()) == nil {
				t.Fatal("unconfirmed cleanup hidden")
			}
			o := c.Store.Catalog[rec.Registration.Scope()]
			if o.Status != "cleanup_blocked" || rec.Lease.EndReason != state || !rec.ManagedGrant || len(rec.Lease.ArchivedPulls) != 1 {
				t.Fatal("missing terminal audit or ownership")
			}
			restart(t, c)
			if _, ok := c.Store.ResolveSource(c.Config, h.hub.r.Fork, h.now); ok {
				t.Fatal("terminal operation issued while cleanup pending")
			}
			h.hub.failRemove = false
			o = cycle(t, c, h)
			if o.Status != state || len(h.hub.users) != 1 || h.hub.users[0].Login != "maintainer" {
				t.Fatal("owned membership not cleaned up")
			}
			h.state = "draft"
			h.emptyList = false
			h.noFork = false
			cycle(t, c, h)
			if len(c.Store.Records) != 1 || len(h.hub.writes) != 2 {
				t.Fatal("terminal operation auto-restored")
			}
		})
	}
}

func TestForkLossRequiresCorroborationAndNewIdentity(t *testing.T) {
	c, h := automaticFixture(t)
	rec := active(t, c, h)
	h.now = h.now.Add(51 * time.Minute)
	h.repoErr = &APIError{Status: 404}
	if c.ReconcileAll(context.Background()) == nil {
		t.Fatal("fork read failure hidden")
	}
	if _, ok := c.Store.ResolveSource(c.Config, h.hub.r.Fork, h.now); ok {
		t.Fatal("unavailable fork issued")
	}
	if rec.Lease.EndReason != "" || !rec.Lease.RenewedAt.IsZero() {
		t.Fatal("404 closed or renewed lease")
	}
	h.noFork = true
	if o := cycle(t, c, h); o.Status != "suspected_missing" {
		t.Fatal(o.Status)
	}
	restart(t, c)
	h.now = h.now.Add(time.Minute)
	o := cycle(t, c, h)
	if o.Status != "fork_removed" || len(h.hub.writes) != 2 {
		t.Fatal("missing deletion cleanup")
	}
	h.noFork = false
	h.repoErr = nil
	h.hub.r.ForkID = 99
	h.pulls[0].Base.Repo.ID = 99
	o = cycle(t, c, h)
	if o.OperationID == rec.Registration.OperationID || len(c.Store.Records) != 2 || c.Store.Records[o.OperationID].Registration.ForkID != 99 {
		t.Fatal("replacement inherited old approval")
	}
}

func TestSuppressionSurvivesRestartAndForkReplacement(t *testing.T) {
	for _, kind := range []string{"pause", "removed", "removed at expiry"} {
		t.Run(kind, func(t *testing.T) {
			c, h := automaticFixture(t)
			rec := active(t, c, h)
			if kind == "pause" {
				c.Config.Discovery[0].Paused = []string{h.hub.r.GHSA}
			} else {
				h.hub.users = []User{{ID: 9, Login: "maintainer"}}
				if kind == "removed at expiry" {
					h.now = rec.deadline()
				}
			}
			o := cycle(t, c, h)
			if o.Suppressed == "" || rec.State != Revoked {
				t.Fatal("no durable suppression")
			}
			c.Config.Discovery[0].Paused = nil
			restart(t, c)
			h.hub.r.ForkID = 21
			h.pulls[0].Base.Repo.ID = 21
			cycle(t, c, h)
			if len(c.Store.Records) != 1 {
				t.Fatal("suppression bypassed")
			}
			c.Config.Discovery[0].Resume = map[string]uint64{h.hub.r.GHSA: 1}
			o = cycle(t, c, h)
			if len(c.Store.Records) != 2 || o.Suppressed != "" {
				t.Fatal("explicit recovery failed")
			}
		})
	}
}

func TestAutomaticPolicyLimitsAndFailurePaths(t *testing.T) {
	for _, kind := range []string{"removed", "hard stop", "outage", "backoff", "disabled manual", "wrong upstream", "preexisting", "manual migration"} {
		t.Run(kind, func(t *testing.T) {
			c, h := automaticFixture(t)
			switch kind {
			case "wrong upstream":
				c.Config.Discovery[0].UpstreamID = 99
				if c.ReconcileAll(context.Background()) == nil || h.calls != 0 {
					t.Fatal("unverified upstream scanned")
				}
				return
			case "disabled manual", "manual migration":
				r := h.hub.r
				r.Enabled = false
				c.Config.Registrations = []Registration{r}
				if kind == "manual migration" {
					c.Config.Discovery = nil
				}
				if err := c.ReconcileAll(context.Background()); err != nil {
					t.Fatal(err)
				}
				restart(t, c)
				c.Config.Discovery = []DiscoveryPolicy{{Upstream: r.Upstream, UpstreamID: r.UpstreamID, Owner: "team", Revision: "r1", LeaseSeconds: 3600, RenewBefore: 600}}
				c.Config.Registrations = nil
				cycle(t, c, h)
				restart(t, c)
				if len(c.Store.Records) != 1 || len(h.hub.writes) != 0 || c.Store.Records[r.OperationID].Fingerprint != r.Fingerprint() {
					t.Fatal("manual history changed")
				}
				return
			case "hard stop":
				c.Config.Discovery[0].NotAfter = h.now.Add(55 * time.Minute)
			case "preexisting":
				h.hub.users = append(h.hub.users, User{ID: 2, Login: "bot"})
				h.hub.accessible = true
			}
			rec := active(t, c, h)
			switch kind {
			case "removed", "preexisting":
				c.Config.Discovery = nil
			case "hard stop":
				h.now = h.now.Add(51 * time.Minute)
				cycle(t, c, h)
				if rec.deadline() != testNow.Add(55*time.Minute) {
					t.Fatal("lease exceeded hard deadline")
				}
				h.now = h.now.Add(5 * time.Minute)
			case "outage", "backoff":
				h.now = h.now.Add(51 * time.Minute)
				h.listErr = &APIError{Status: 429, RetryAt: h.now.Add(time.Minute)}
				if c.ReconcileAll(context.Background()) == nil || !rec.Lease.RenewedAt.IsZero() {
					t.Fatal("failed listing renewed")
				}
				calls := h.calls
				cycle(t, c, h)
				if h.calls != calls {
					t.Fatal("rate limit ignored")
				}
				if kind == "backoff" {
					return
				}
				h.now = h.now.Add(10 * time.Minute)
				_ = c.ReconcileAll(context.Background())
				if rec.State != Revoked || rec.ManagedGrant {
					t.Fatal("outage prevented expiry")
				}
				return
			}
			if err := c.ReconcileAll(context.Background()); err != nil {
				t.Fatal(err)
			}
			if rec.State != Revoked || rec.ManagedGrant {
				t.Fatal("active after expiry/removal")
			}
			if kind == "preexisting" && len(h.hub.writes) != 0 {
				t.Fatal("external grant removed")
			}
		})
	}
}

func TestDiscoveryPagination(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if r.Method != "GET" || q.Get("per_page") == "" {
			t.Error("invalid read")
		}
		switch r.URL.Path {
		case "/repos/org/project/security-advisories":
			if q.Get("after") == "" {
				w.Header().Set("Link", `<https://api.github.com/repositories/10/security-advisories?after=opaque%2Bvalue>; rel="next"`)
			} else if q.Get("after") != "opaque+value" {
				t.Error("lost cursor")
			}
			fmt.Fprint(w, `[{"ghsa_id":"GHSA-aaaa-bbbb-cccc","state":"draft"}]`)
		case "/repos/org/private/pulls":
			if q.Get("page") == "" {
				w.Header().Set("Link", `<https://api.github.com/repositories/20/pulls?page=2>; rel="next"`)
			}
			fmt.Fprint(w, `[{"number":1}]`)
		default:
			t.Error("unexpected path")
		}
	}))
	defer srv.Close()
	client := NewClient("fixture")
	client.base = srv.URL
	a, e := client.Drafts(context.Background(), "org/project")
	if e != nil || len(a) != 2 {
		t.Fatal("draft pagination", e)
	}
	pr, e := client.Pulls(context.Background(), "org/private")
	if e != nil || len(pr) != 2 {
		t.Fatal("pull pagination", e)
	}
}

func TestRejectUnsafeDiscoveryInputs(t *testing.T) {
	c, h := automaticFixture(t)
	cfg := c.Config
	cfg.AdminTokenFile = "a"
	cfg.SourceTokenFile = "b"
	cfg.InvitationTokenFile = "c"
	if e := cfg.Validate(); e != nil {
		t.Fatal(e)
	}
	for _, mutate := range []func(*DiscoveryPolicy){
		func(p *DiscoveryPolicy) { p.Upstream = "org/*" },
		func(p *DiscoveryPolicy) { p.UpstreamID = 0 },
		func(p *DiscoveryPolicy) { p.RenewBefore = p.LeaseSeconds },
		func(p *DiscoveryPolicy) { p.LeaseSeconds = -1 },
		func(p *DiscoveryPolicy) { p.Paused = []string{"*"} },
	} {
		p := cfg.Discovery[0]
		mutate(&p)
		bad := cfg
		bad.Discovery = []DiscoveryPolicy{p}
		if bad.Validate() == nil {
			t.Fatal("invalid policy accepted")
		}
	}
	rec := active(t, c, h)
	data, err := os.ReadFile(filepath.Join(c.Store.dir, "ledger.json"))
	if err != nil {
		t.Fatal(err)
	}
	var snapshot Ledger
	if err = json.Unmarshal(data, &snapshot); err != nil {
		t.Fatal(err)
	}
	delete(snapshot.Catalog, rec.Registration.Scope())
	data, _ = json.Marshal(snapshot)
	if _, err = DecodeLedger(data); err == nil {
		t.Fatal("accepted orphan lease")
	}
	h.prErr = errors.New("private detail")
	if c.ReconcileAll(context.Background()) == nil {
		t.Fatal("expected denial")
	}
	data, _ = os.ReadFile(filepath.Join(c.Store.dir, "ledger.json"))
	if strings.Contains(string(data), "private detail") {
		t.Fatal("upstream body leaked")
	}
}
