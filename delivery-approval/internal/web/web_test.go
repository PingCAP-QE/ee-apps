package web

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/metrics"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

type fakeAuth struct {
	identity *auth.Identity
	err      error
}

func (f fakeAuth) Validate(context.Context, string) (*auth.Identity, error) {
	return f.identity, f.err
}

type fakeStore struct {
	mu            sync.Mutex
	cards         map[string][]store.ApprovalCard
	requests      map[string]*store.Request
	pending       []*store.Request
	pendingCount  int
	recentCount   int
	created       *store.Request
	transitions   []string
	getErr        error
	transitionErr error
}

func newFakeStore() *fakeStore {
	return &fakeStore{requests: map[string]*store.Request{}, cards: map[string][]store.ApprovalCard{}}
}

func (f *fakeStore) Ready(context.Context) error { return nil }
func (f *fakeStore) CreateRequest(_ context.Context, req *store.Request) error {
	if req.ID == "" {
		req.ID = "req-1"
	}
	f.created = req
	f.requests[req.ID] = req
	return nil
}
func (f *fakeStore) GetRequest(_ context.Context, id string) (*store.Request, error) {
	if f.getErr != nil {
		return nil, f.getErr
	}
	req, ok := f.requests[id]
	if !ok {
		return nil, store.ErrNotFound
	}
	return req, nil
}
func (f *fakeStore) ListByRequester(context.Context, string, int) ([]*store.Request, error) {
	out := make([]*store.Request, 0, len(f.requests))
	for _, req := range f.requests {
		out = append(out, req)
	}
	return out, nil
}
func (f *fakeStore) CountPendingByRequester(context.Context, string) (int, error) {
	return f.pendingCount, nil
}
func (f *fakeStore) CountRequestsSince(context.Context, string, time.Time) (int, error) {
	return f.recentCount, nil
}
func (f *fakeStore) ListExpired(context.Context, time.Time, int) ([]*store.Request, error) {
	return nil, nil
}
func (f *fakeStore) ListPending(context.Context, int) ([]*store.Request, error) {
	return f.pending, nil
}
func (f *fakeStore) Transition(_ context.Context, id string, from, to store.Status, actor, note string, _ time.Time) (bool, error) {
	req, ok := f.requests[id]
	if !ok || req.Status != from {
		return false, nil
	}
	req.Status = to
	if f.transitionErr != nil {
		return false, f.transitionErr
	}
	req.ApproverEmail = actor
	req.DecisionNote = note
	f.transitions = append(f.transitions, id+"->"+string(to))
	return true, nil
}
func (f *fakeStore) SetDelivery(context.Context, string, store.DeliveryStatus, int, string) error {
	return nil
}
func (f *fakeStore) AppendEvent(context.Context, *store.Event) error            { return nil }
func (f *fakeStore) SetFileShare(context.Context, string, store.SharePin) error { return nil }
func (f *fakeStore) SaveFileCiphertext(context.Context, string, []byte) error   { return nil }
func (f *fakeStore) ClearFileCiphertext(context.Context, string) error          { return nil }
func (f *fakeStore) MarkFileDelivered(context.Context, string, time.Time) error { return nil }
func (f *fakeStore) SaveApprovalCards(_ context.Context, requestID string, cards []store.ApprovalCard) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.cards[requestID] = append(f.cards[requestID], cards...)
	return nil
}

func (f *fakeStore) ListApprovalCards(_ context.Context, requestID string) ([]store.ApprovalCard, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]store.ApprovalCard(nil), f.cards[requestID]...), nil
}

func (f *fakeStore) Close() error { return nil }

func testConfig(t *testing.T) *config.Manager {
	t.Helper()
	cfg := config.Default()
	cfg.PublicURL = "https://approvals.example.com"
	cfg.DLBaseURL = "http://dl-management:80"
	cfg.OIDCClientID = "client-id.apps.googleusercontent.com"
	cfg.AllowedEmailDomains = []string{"example.com"}
	cfg.ApproverEmails = []string{"approver@example.com"}
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	return config.NewManager(cfg)
}

func requestWithToken(method, target string, body io.Reader) *http.Request {
	r := httptest.NewRequest(method, target, body)
	r.Header.Set("X-Approval-Id-Token", "token")
	return r
}

type fakeRevoker struct {
	shares []string
}

func (f *fakeRevoker) RevokeShare(_ context.Context, shareID string) error {
	f.shares = append(f.shares, shareID)
	return nil
}

type fakeDeliverer struct {
	ch  chan string
	err error
}

func (f *fakeDeliverer) Deliver(_ context.Context, id string) error {
	f.ch <- id
	return f.err
}

func TestApproveTriggersDelivery(t *testing.T) {
	st := newFakeStore()
	st.requests["req-1"] = &store.Request{ID: "req-1", RequesterEmail: "requester@example.com", Status: store.StatusPending}
	d := &fakeDeliverer{ch: make(chan string, 1)}
	h := New(Options{Store: st, Config: testConfig(t), Auth: fakeAuth{identity: &auth.Identity{Email: "approver@example.com"}}, Delivery: d, Metrics: &metrics.Metrics{}})

	checkAPI(t, h, portalRequest(reviewer, "/requests/req-1/approve", "{}"), 200)
	select {
	case id := <-d.ch:
		if id != "req-1" {
			t.Fatalf("delivered id = %q", id)
		}
	case <-time.After(time.Second):
		t.Fatal("approval did not trigger delivery")
	}
}

type fakeApprovalNotifier struct {
	ch    chan string
	cards []store.ApprovalCard
	err   error
}

func (f *fakeApprovalNotifier) NotifyApproval(_ context.Context, req *store.Request) ([]store.ApprovalCard, error) {
	f.ch <- req.ID
	return f.cards, f.err
}

// fakeCardUpdater records the card patches the handler issues after a decision.
type fakeCardUpdater struct {
	mu      sync.Mutex
	updates []cardUpdate
}

type cardUpdate struct {
	requestID string
	outcome   string
	actor     string
	note      string
	cards     int
}

func (f *fakeCardUpdater) UpdateApprovalCards(_ context.Context, req *store.Request, cards []store.ApprovalCard, outcome, actor, note string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.updates = append(f.updates, cardUpdate{requestID: req.ID, outcome: outcome, actor: actor, note: note, cards: len(cards)})
	return nil
}

func (f *fakeCardUpdater) wait(t *testing.T) []cardUpdate {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		f.mu.Lock()
		if len(f.updates) > 0 {
			out := append([]cardUpdate(nil), f.updates...)
			f.mu.Unlock()
			return out
		}
		f.mu.Unlock()
		time.Sleep(10 * time.Millisecond)
	}
	return nil
}

type fakeDecisionNotifier struct {
	ch       chan string
	decision string
}

func (f *fakeDecisionNotifier) NotifyDecision(_ context.Context, _ *store.Request, decision, _ string) error {
	f.decision = decision
	f.ch <- decision
	return nil
}

func TestRejectAndRevokeNotify(t *testing.T) {
	st := newFakeStore()
	st.requests["req-1"] = &store.Request{ID: "req-1", RequesterEmail: "requester@example.com", Status: store.StatusPending}
	n := &fakeDecisionNotifier{ch: make(chan string, 2)}
	h := New(Options{Store: st, Config: testConfig(t), Auth: fakeAuth{identity: &auth.Identity{Email: "approver@example.com"}}, DecisionNotifier: n, Metrics: &metrics.Metrics{}})
	checkAPI(t, h, portalRequest(reviewer, "/requests/req-1/reject", `{"note":"no"}`), 200)
	select {
	case got := <-n.ch:
		if got != "rejected" {
			t.Fatalf("decision = %q", got)
		}
	case <-time.After(time.Second):
		t.Fatal("reject did not notify")
	}

	st.requests["req-2"] = &store.Request{ID: "req-2", RequesterEmail: "requester@example.com", Status: store.StatusPending}
	requester := New(Options{Store: st, Config: testConfig(t), Auth: fakeAuth{identity: &auth.Identity{Email: "requester@example.com", Subject: "owner"}}, DecisionNotifier: n, Metrics: &metrics.Metrics{}})
	checkAPI(t, requester, portalRequest("requester@example.com", "/requests/req-2/revoke", `{"expectedStatus":"pending"}`), 200)
	select {
	case got := <-n.ch:
		if got != "revoked" {
			t.Fatalf("decision = %q", got)
		}
	case <-time.After(time.Second):
		t.Fatal("revoke did not notify")
	}
}

func TestCreateRecordsApprovalCards(t *testing.T) {
	st := newFakeStore()
	n := &fakeApprovalNotifier{ch: make(chan string, 1), cards: []store.ApprovalCard{{ApproverEmail: "approver@example.com", MessageID: "om-1"}}}
	h := New(Options{Store: st, Config: testConfig(t), Auth: fakeAuth{identity: &auth.Identity{Email: "requester@example.com", Subject: "owner"}}, ApprovalNotifier: n, Metrics: &metrics.Metrics{}})
	checkAPI(t, h, portalRequest("requester@example.com", "/requests", createJSON), 201)
	select {
	case id := <-n.ch:
		if id == "" || id != st.created.ID {
			t.Fatal("notified for wrong request")
		}
	case <-time.After(time.Second):
		t.Fatal("missing approval notification")
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		st.mu.Lock()
		saved := append([]store.ApprovalCard(nil), st.cards[st.created.ID]...)
		st.mu.Unlock()
		if len(saved) == 1 && saved[0].MessageID == "om-1" {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("approval card ids were not persisted")
}

func TestApprovePatchesCards(t *testing.T) {
	st := newFakeStore()
	st.requests["req-1"] = &store.Request{ID: "req-1", RequesterEmail: "requester@example.com", Status: store.StatusPending}
	st.cards["req-1"] = []store.ApprovalCard{{ApproverEmail: "approver@example.com", MessageID: "om-1"}}
	updater := &fakeCardUpdater{}
	h := New(Options{
		Store:   st,
		Config:  testConfig(t),
		Auth:    fakeAuth{identity: &auth.Identity{Email: "approver@example.com"}},
		Cards:   updater,
		Metrics: &metrics.Metrics{},
	})
	checkAPI(t, h, portalRequest(reviewer, "/requests/req-1/approve", `{"note":"looks good"}`), 200)
	updates := updater.wait(t)
	if len(updates) != 1 {
		t.Fatalf("updates = %+v", updates)
	}
	if updates[0].outcome != string(store.StatusApproved) || updates[0].actor != "approver@example.com" || updates[0].cards != 1 {
		t.Fatalf("update = %+v", updates[0])
	}
}
