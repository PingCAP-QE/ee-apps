package onboarding

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

var testNow = time.Date(2026, 12, 14, 12, 0, 0, 0, time.UTC)

func registration() Registration {
	return Registration{OperationID: "op-1", ApprovedBy: "security-operator", ApprovedAt: testNow.Add(-time.Minute),
		ExpiresAt: testNow.Add(time.Hour), Enabled: true, UpstreamID: 10, Upstream: "owner/upstream",
		GHSA: "GHSA-aaaa-bbbb-cccc", ForkID: 20, Fork: "owner/private-fork", InviterIDs: []int64{1}}
}

type fakeHub struct {
	r              Registration
	users          []User
	accessible     bool
	invites        []Invitation
	writes         [][]string
	accepts        int
	lostAccept     bool
	failRemove     bool
	limitGrantOnce bool
	wrongIdentity  string
	beforeGrant    func()
}
type fakeGitHub struct {
	role string
	hub  *fakeHub
}

func (f fakeGitHub) Identity(context.Context) (User, error) {
	id := int64(2)
	login := "bot"
	if f.role == "admin" {
		id, login = 1, "manager"
	}
	if f.hub.wrongIdentity == f.role {
		id = 999
	}
	return User{ID: id, Login: login}, nil
}
func (f fakeGitHub) Repo(_ context.Context, name string) (Repository, error) {
	if name == f.hub.r.Upstream {
		return Repository{ID: 10, FullName: name}, nil
	}
	if f.role == "source" && !f.hub.accessible {
		return Repository{}, &APIError{Status: 404}
	}
	return Repository{ID: f.hub.r.ForkID, FullName: name, Private: true}, nil
}
func (f fakeGitHub) Advisory(context.Context, Registration) (Advisory, error) {
	if f.role == "source" && !f.hub.accessible {
		return Advisory{}, &APIError{Status: 404}
	}
	return Advisory{GHSA: f.hub.r.GHSA, State: "draft", Fork: &Repository{ID: f.hub.r.ForkID, FullName: f.hub.r.Fork, Private: true},
		Users: append([]User{}, f.hub.users...), Teams: []struct {
			ID int64 `json:"id"`
		}{{ID: 7}}}, nil
}
func (f fakeGitHub) SetUsers(_ context.Context, _ Registration, names []string) (Receipt, error) {
	if f.role != "admin" {
		return Receipt{}, errors.New("wrong_client")
	}
	includeBot := false
	for _, name := range names {
		if name == "bot" {
			includeBot = true
		}
	}
	if !includeBot && f.hub.failRemove {
		return Receipt{Status: 503}, &APIError{Status: 503}
	}
	if includeBot && f.hub.limitGrantOnce {
		f.hub.limitGrantOnce = false
		return Receipt{Status: 429}, &APIError{Status: 429, RetryAt: testNow.Add(time.Minute)}
	}
	if includeBot && f.hub.beforeGrant != nil {
		f.hub.beforeGrant()
	}
	f.hub.writes = append(f.hub.writes, append([]string{}, names...))
	f.hub.users = []User{}
	for _, name := range names {
		id := int64(9)
		if name == "bot" {
			id = 2
		}
		f.hub.users = append(f.hub.users, User{ID: id, Login: name})
	}
	if !includeBot {
		f.hub.accessible = false
	}
	return Receipt{Status: 200, RequestID: "grant-request"}, nil
}
func (f fakeGitHub) Invitations(context.Context) ([]Invitation, error) {
	if f.role != "invite" {
		return nil, errors.New("wrong_client")
	}
	return f.hub.invites, nil
}
func (f fakeGitHub) Accept(_ context.Context, id int64) (Receipt, error) {
	if f.role != "invite" || id != 50 {
		return Receipt{}, errors.New("wrong_invitation")
	}
	f.hub.accepts++
	f.hub.accessible = true
	f.hub.invites = nil
	if f.hub.lostAccept {
		return Receipt{}, errors.New("github_transport_error")
	}
	return Receipt{Status: 204, RequestID: "accept-request"}, nil
}
func (f fakeGitHub) ProbeRefs(context.Context, string) error {
	if f.role != "source" || !f.hub.accessible {
		return &APIError{Status: 404}
	}
	return nil
}

func fixture(t *testing.T) (*Controller, *fakeHub) {
	t.Helper()
	store, err := OpenStore(filepath.Join(t.TempDir(), "ledger"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	r := registration()
	hub := &fakeHub{r: r, users: []User{{ID: 9, Login: "maintainer"}}}
	hub.invites = []Invitation{{ID: 50, Repository: Repository{ID: 20, FullName: r.Fork, Private: true}, Invitee: User{ID: 2},
		Inviter: User{ID: 1}, Permissions: "write", CreatedAt: testNow}}
	c := &Controller{Config: Config{BotID: 2, AdminID: 1, Registrations: []Registration{r}}, Store: store,
		Admin: fakeGitHub{"admin", hub}, Inviter: fakeGitHub{"invite", hub}, Source: fakeGitHub{"source", hub}, Now: func() time.Time { return testNow }}
	return c, hub
}

func ready(t *testing.T, c *Controller) {
	t.Helper()
	for range 2 {
		if err := c.ReconcileAll(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if c.Store.Records["op-1"].State != AccessReady {
		t.Fatal("not access ready")
	}
}

func TestGrantAcceptVerifyAndDurableIntent(t *testing.T) {
	c, h := fixture(t)
	h.beforeGrant = func() {
		data, err := os.ReadFile(filepath.Join(c.Store.dir, "ledger.json"))
		if err != nil {
			t.Fatal(err)
		}
		var records map[string]*Record
		if err := json.Unmarshal(data, &records); err != nil {
			t.Fatal(err)
		}
		if records["op-1"].State != Granting || !records["op-1"].ManagedGrant {
			t.Fatal("mutation preceded durable grant intent")
		}
	}
	ready(t, c)
	r := c.Store.Records["op-1"]
	if h.accepts != 1 || len(h.writes) != 1 || r.InvitationID != 50 || r.VerifiedAt.IsZero() {
		t.Fatalf("incomplete result: %+v", r)
	}
	if !reflect.DeepEqual(h.writes[0], []string{"bot", "maintainer"}) {
		t.Fatal("other member not preserved")
	}
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if h.accepts != 1 || len(h.writes) != 1 {
		t.Fatal("idempotent reconcile repeated mutation")
	}
}

func TestLostAcceptanceResponseReconcilesAfterRestart(t *testing.T) {
	c, h := fixture(t)
	h.lostAccept = true
	if err := c.ReconcileAll(context.Background()); err == nil {
		t.Fatal("lost response not surfaced")
	}
	dir := c.Store.dir
	c.Store.Close()
	store, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	c.Store = store
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if store.Records["op-1"].State != AccessReady || h.accepts != 1 {
		t.Fatal("did not reconcile external success")
	}
}

func TestManualRemovalNeverAutomaticallyReadds(t *testing.T) {
	c, h := fixture(t)
	ready(t, c)
	h.users = []User{{ID: 9, Login: "maintainer"}}
	h.accessible = false
	for range 3 {
		if err := c.ReconcileAll(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if c.Store.Records["op-1"].State != Revoked || len(h.writes) != 1 {
		t.Fatal("manual revocation healed itself")
	}
	h.users = append(h.users, User{ID: 2, Login: "bot"})
	h.accessible = true
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(h.writes) != 1 || c.Store.Records["op-1"].State != Revoked {
		t.Fatal("old operation altered a later external grant")
	}
}

func TestRateLimitBackoffRetriesOnlyRejectedGrant(t *testing.T) {
	c, h := fixture(t)
	h.limitGrantOnce = true
	if err := c.ReconcileAll(context.Background()); err == nil {
		t.Fatal("rate limit not surfaced")
	}
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(h.writes) != 0 || h.accepts != 0 {
		t.Fatal("backoff ignored")
	}
	c.Now = func() time.Time { return testNow.Add(2 * time.Minute) }
	ready(t, c)
	if len(h.writes) != 1 || h.accepts != 1 {
		t.Fatal("rejected request not reconciled after backoff")
	}
}

func TestExplicitWithdrawalAndSameOperationCannotReactivate(t *testing.T) {
	c, h := fixture(t)
	ready(t, c)
	c.Config.Registrations[0].Enabled = false
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(h.writes[1], []string{"maintainer"}) {
		t.Fatal("wrong withdrawal payload")
	}
	c.Config.Registrations[0].Enabled = true
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(h.writes) != 2 || c.Store.Records["op-1"].State != Revoked {
		t.Fatal("revoked operation reactivated")
	}
}

func TestExpiredApprovalNeverAcceptsInvitation(t *testing.T) {
	c, h := fixture(t)
	c.Config.Registrations[0].ExpiresAt = testNow.Add(-time.Second)
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(h.writes) != 0 || h.accepts != 0 || c.Store.Records["op-1"].State != Revoked {
		t.Fatal("expired operation mutated GitHub")
	}
}

func TestPreexistingMembershipIsNotRemovedByController(t *testing.T) {
	c, h := fixture(t)
	h.users = append(h.users, User{ID: 2, Login: "bot"})
	h.accessible = true
	ready(t, c)
	c.Config.Registrations[0].Enabled = false
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(h.writes) != 0 || c.Store.Records["op-1"].ManagedGrant {
		t.Fatal("removed pre-existing authorization")
	}
}

func TestWrongIdentityAndForkFailBeforeMutation(t *testing.T) {
	for _, changed := range []string{"admin", "source", "invite", "fork"} {
		t.Run(changed, func(t *testing.T) {
			c, h := fixture(t)
			if changed == "fork" {
				h.r.ForkID++
			} else {
				h.wrongIdentity = changed
			}
			_ = c.ReconcileAll(context.Background())
			if len(h.writes) != 0 || h.accepts != 0 || c.Store.Records["op-1"].State == AccessReady {
				t.Fatal("invalid identity reached mutation/readiness")
			}
		})
	}
}

func TestUnknownInvitationAndAmbiguityAreNotAccepted(t *testing.T) {
	for _, ambiguous := range []bool{false, true} {
		c, h := fixture(t)
		if ambiguous {
			h.invites = append(h.invites, h.invites[0])
		} else {
			h.invites[0].Inviter.ID = 999
		}
		_ = c.ReconcileAll(context.Background())
		if h.accepts != 0 || c.Store.Records["op-1"].State == AccessReady {
			t.Fatal("unauthorized invitation accepted")
		}
	}
}

func TestPriorWithdrawalBlocksNewOperation(t *testing.T) {
	c, h := fixture(t)
	ready(t, c)
	h.failRemove = true
	next := registration()
	next.OperationID = "op-2"
	c.Config.Registrations = []Registration{next}
	if err := c.ReconcileAll(context.Background()); err == nil {
		t.Fatal("failed withdrawal not surfaced")
	}
	if c.Store.Records["op-2"] != nil || len(h.writes) != 1 {
		t.Fatal("new operation raced pending withdrawal")
	}
}

func TestUnknownGrantOutcomeDoesNotRepeatWrite(t *testing.T) {
	c, h := fixture(t)
	r := registration()
	c.Store.Records[r.OperationID] = &Record{Registration: r, Fingerprint: r.Fingerprint(), BotID: 2, State: Granting, ManagedGrant: true, GrantAttemptAt: testNow}
	if err := c.Store.Save(); err != nil {
		t.Fatal(err)
	}
	if err := c.ReconcileAll(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(h.writes) != 0 || c.Store.Records[r.OperationID].State != Blocked {
		t.Fatal("unknown grant retried blindly")
	}
}

func TestInvitationBinding(t *testing.T) {
	r := registration()
	valid := Invitation{ID: 50, Repository: Repository{ID: 20, FullName: r.Fork, Private: true}, Invitee: User{ID: 2}, Inviter: User{ID: 1}, Permissions: "write", CreatedAt: testNow}
	if !MatchesInvitation(valid, r, 2, testNow) {
		t.Fatal("valid invitation rejected")
	}
	for _, mutate := range []func(*Invitation){
		func(i *Invitation) { i.Repository.ID++ }, func(i *Invitation) { i.Repository.FullName = "owner/other" },
		func(i *Invitation) { i.Repository.Private = false }, func(i *Invitation) { i.Invitee.ID++ }, func(i *Invitation) { i.Inviter.ID++ },
		func(i *Invitation) { i.Permissions = "admin" }, func(i *Invitation) { i.Expired = true },
		func(i *Invitation) { i.CreatedAt = r.ApprovedAt.Add(-time.Hour) }, func(i *Invitation) { i.CreatedAt = testNow.Add(time.Hour) },
	} {
		i := valid
		mutate(&i)
		if MatchesInvitation(i, r, 2, testNow) {
			t.Fatal("invalid invitation matched")
		}
	}
}

func TestReadinessBindsValidatedSourceCredential(t *testing.T) {
	original, _ := fixture(t)
	cfg := original.Config
	dir := t.TempDir()
	cfg.AdminTokenFile = filepath.Join(dir, "admin")
	cfg.InvitationTokenFile = filepath.Join(dir, "invite")
	cfg.SourceTokenFile = filepath.Join(dir, "source")
	for path, token := range map[string]string{cfg.AdminTokenFile: "admin-token", cfg.InvitationTokenFile: "invite-token", cfg.SourceTokenFile: "source-token-A"} {
		if err := os.WriteFile(path, []byte(token), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, token := range []string{"source-token-A", "source-token-B"} {
		if err := os.WriteFile(cfg.SourceTokenFile, []byte(token), 0600); err != nil {
			t.Fatal(err)
		}
		c, err := NewController(cfg, original.Store)
		if err != nil {
			t.Fatal(err)
		}
		c.Admin, c.Inviter, c.Source, c.Now = original.Admin, original.Inviter, original.Source, original.Now
		ready(t, c)
		encoded, err := json.Marshal(c.Store.Records["op-1"])
		if err != nil {
			t.Fatal(err)
		}
		var record map[string]any
		if err := json.Unmarshal(encoded, &record); err != nil {
			t.Fatal(err)
		}
		want := fmt.Sprintf("%x", sha256.Sum256([]byte(token)))
		if record["source_credential_fingerprint"] != want {
			t.Fatal("readiness is not bound to the credential actually checked")
		}
		if strings.Contains(string(encoded), token) {
			t.Fatal("ledger persisted plaintext credential")
		}
	}
}
