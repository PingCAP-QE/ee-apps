package approval

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/go-sql-driver/mysql"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

type fakeStore struct {
	expired       []*store.Request
	transitions   []string
	listErr       error
	firstListErr  error
	lists         int
	transitionErr error
}

func (f *fakeStore) Ready(context.Context) error                         { return nil }
func (f *fakeStore) CreateRequest(context.Context, *store.Request) error { return nil }
func (f *fakeStore) GetRequest(context.Context, string) (*store.Request, error) {
	return nil, store.ErrNotFound
}
func (f *fakeStore) ListByRequester(context.Context, string, int) ([]*store.Request, error) {
	return nil, nil
}
func (f *fakeStore) CountPendingByRequester(context.Context, string) (int, error) { return 0, nil }
func (f *fakeStore) CountRequestsSince(context.Context, string, time.Time) (int, error) {
	return 0, nil
}
func (f *fakeStore) ListExpired(context.Context, time.Time, int) ([]*store.Request, error) {
	f.lists++
	if f.lists == 1 && f.firstListErr != nil {
		return nil, f.firstListErr
	}
	return f.expired, f.listErr
}
func (f *fakeStore) ListPending(context.Context, int) ([]*store.Request, error) { return nil, nil }
func (f *fakeStore) Transition(_ context.Context, id string, from, to store.Status, _, _ string, _ time.Time) (bool, error) {
	if from != store.StatusPending && from != store.StatusApproved {
		return false, nil
	}
	f.transitions = append(f.transitions, id)
	return true, f.transitionErr
}
func (f *fakeStore) SetDelivery(context.Context, string, store.DeliveryStatus, int, string) error {
	return nil
}
func (f *fakeStore) AppendEvent(context.Context, *store.Event) error            { return nil }
func (f *fakeStore) SetFileShare(context.Context, string, store.SharePin) error { return nil }
func (f *fakeStore) SaveFileCiphertext(context.Context, string, []byte) error   { return nil }
func (f *fakeStore) ClearFileCiphertext(context.Context, string) error          { return nil }
func (f *fakeStore) MarkFileDelivered(context.Context, string, time.Time) error { return nil }
func (f *fakeStore) SaveApprovalCards(context.Context, string, []store.ApprovalCard) error {
	return nil
}

func (f *fakeStore) ListApprovalCards(context.Context, string) ([]store.ApprovalCard, error) {
	return nil, nil
}

func (f *fakeStore) Close() error { return nil }

type fakeRevoker struct {
	shares []string
	err    error
}

func (f *fakeRevoker) RevokeShare(_ context.Context, shareID string) error {
	f.shares = append(f.shares, shareID)
	return f.err
}

func TestSweepExpiresOnlyPendingAndApproved(t *testing.T) {
	st := &fakeStore{expired: []*store.Request{
		{ID: "pending", Status: store.StatusPending},
		{ID: "approved", Status: store.StatusApproved, Files: []store.File{{ShareID: "share-1"}, {ShareID: ""}}},
		{ID: "rejected", Status: store.StatusRejected},
		{ID: "revoked", Status: store.StatusRevoked},
	}}
	revoker := &fakeRevoker{}
	s := NewSweeper(st, revoker, nil)
	s.sweep(context.Background())

	if len(st.transitions) != 2 || st.transitions[0] != "pending" || st.transitions[1] != "approved" {
		t.Fatalf("transitions = %v", st.transitions)
	}
	if len(revoker.shares) != 1 || revoker.shares[0] != "share-1" {
		t.Fatalf("revoked shares = %v", revoker.shares)
	}
}

func TestSweepContinuesWhenRevokeFails(t *testing.T) {
	st := &fakeStore{expired: []*store.Request{{
		ID: "approved", Status: store.StatusApproved,
		Files: []store.File{{ShareID: "share-1"}},
	}}}
	s := NewSweeper(st, &fakeRevoker{err: errors.New("revoke failed")}, nil)
	s.sweep(context.Background())
	if len(st.transitions) != 1 {
		t.Fatalf("transition did not happen after revoke failure: %v", st.transitions)
	}
}

func TestSweepListErrorIsBestEffort(t *testing.T) {
	st := &fakeStore{listErr: errors.New("db down")}
	NewSweeper(st, nil, nil).sweep(context.Background())
	if len(st.transitions) != 0 {
		t.Fatalf("unexpected transitions: %v", st.transitions)
	}
}

func TestSweepTransitionErrorDoesNotPanic(t *testing.T) {
	st := &fakeStore{expired: []*store.Request{{ID: "pending", Status: store.StatusPending}}, transitionErr: errors.New("db down")}
	NewSweeper(st, nil, nil).sweep(context.Background())
	if len(st.transitions) != 1 {
		t.Fatalf("transitions = %v", st.transitions)
	}
}

func TestRunSweepsOnceAndStops(t *testing.T) {
	st := &fakeStore{expired: []*store.Request{{ID: "pending", Status: store.StatusPending}}}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	NewSweeper(st, nil, nil).Run(ctx)
	if len(st.transitions) != 1 {
		t.Fatalf("transitions = %v", st.transitions)
	}
}

type fakeNotifier struct {
	requests []string
	hadLinks []bool
	err      error
}

func (f *fakeNotifier) NotifyExpired(_ context.Context, req *store.Request, hadLinks bool) error {
	f.requests = append(f.requests, req.ID)
	f.hadLinks = append(f.hadLinks, hadLinks)
	return f.err
}

func TestSweepNotifiesTheRequester(t *testing.T) {
	st := &fakeStore{expired: []*store.Request{
		{ID: "pending-one", RequesterEmail: "requester@example.com", Status: store.StatusPending},
		{ID: "approved-one", RequesterEmail: "requester@example.com", Status: store.StatusApproved},
	}}
	notifier := &fakeNotifier{}
	s := NewSweeper(st, nil, nil)
	s.Notifier = notifier
	s.sweep(context.Background())

	if len(notifier.requests) != 2 {
		t.Fatalf("notified %v, want both requests", notifier.requests)
	}
	// List order: a pending request never had links, an approved one did.
	if notifier.hadLinks[0] || !notifier.hadLinks[1] {
		t.Fatalf("hadLinks = %v, want [false true] in list order", notifier.hadLinks)
	}
}

func TestSweepSurvivesNotificationFailure(t *testing.T) {
	st := &fakeStore{expired: []*store.Request{
		{ID: "one", Status: store.StatusApproved},
	}}
	s := NewSweeper(st, nil, nil)
	s.Notifier = &fakeNotifier{err: errors.New("lark down")}
	s.sweep(context.Background())

	if len(st.transitions) != 1 {
		t.Fatalf("transitions = %v, want the request expired anyway", st.transitions)
	}
}

func TestSweepRetriesDisconnectedReadBeforeSideEffects(t *testing.T) {
	st := &fakeStore{
		firstListErr: fmt.Errorf("read: %w", mysql.ErrInvalidConn),
		expired: []*store.Request{{
			ID: "one", Status: store.StatusApproved, Files: []store.File{{ShareID: "share-1"}},
		}},
	}
	revoker := &fakeRevoker{}
	notifier := &fakeNotifier{}
	s := NewSweeper(st, revoker, nil)
	s.Notifier = notifier
	s.sweep(context.Background())
	if st.lists != 2 || len(st.transitions) != 1 || len(revoker.shares) != 1 || len(notifier.requests) != 1 {
		t.Fatalf("reads=%d transitions=%v revocations=%v notifications=%v", st.lists, st.transitions, revoker.shares, notifier.requests)
	}
}

func TestSweepBoundsReadRetriesAndRedactsFailure(t *testing.T) {
	for _, tc := range []struct {
		name   string
		err    error
		reads  int
		reason string
	}{
		{"disconnected", fmt.Errorf("private data: %w", mysql.ErrInvalidConn), 2, "connection"},
		{"permanent", errors.New("private data"), 1, "query"},
		{"timeout", context.DeadlineExceeded, 2, "timeout"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			st := &fakeStore{listErr: tc.err}
			var buf bytes.Buffer
			NewSweeper(st, nil, log.New(&buf, "", 0)).sweep(context.Background())
			if st.lists != tc.reads || len(st.transitions) != 0 {
				t.Fatalf("reads=%d transitions=%v", st.lists, st.transitions)
			}
			if !strings.Contains(buf.String(), "reason="+tc.reason) || strings.Contains(buf.String(), "private data") {
				t.Fatalf("unexpected log %q", buf.String())
			}
		})
	}
}

func TestSweepDoesNotRetryAfterCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	st := &fakeStore{listErr: mysql.ErrInvalidConn}
	NewSweeper(st, nil, nil).sweep(ctx)
	if st.lists > 1 {
		t.Fatalf("retried after cancellation, reads=%d", st.lists)
	}
}

type stalledExpiryRead struct {
	*fakeStore
	calls      int
	stallFinal bool
}

func (f *stalledExpiryRead) ListExpired(ctx context.Context, before time.Time, batch int) ([]*store.Request, error) {
	f.calls++
	if f.calls == 1 || (f.stallFinal && f.calls == 3) {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return f.fakeStore.ListExpired(ctx, before, batch)
}

func TestSweepReservesTimeForSecondRead(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		st := &stalledExpiryRead{fakeStore: &fakeStore{expired: []*store.Request{{ID: "pending", Status: store.StatusPending}}}}
		start := time.Now()
		NewSweeper(st, nil, nil).sweep(context.Background())
		if st.calls != 2 || len(st.transitions) != 1 || time.Since(start) >= 10*time.Second {
			t.Fatalf("expected recovery within read budget, calls=%d transitions=%v elapsed=%v", st.calls, st.transitions, time.Since(start))
		}
	})
}

func TestSweepDoesNotRetryExpiredParent(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		st := &stalledExpiryRead{fakeStore: &fakeStore{}}
		NewSweeper(st, nil, nil).sweep(ctx)
		if st.calls != 1 {
			t.Fatalf("expected one call before parent deadline, got %d", st.calls)
		}
	})
}

func TestSweepTimeoutThenDisconnect(t *testing.T) {
	for _, tc := range []struct {
		name      string
		timeout   time.Duration
		secondErr error
		finalErr  error
		calls     int
		actions   int
	}{
		{"recovers", time.Minute, fmt.Errorf("read: %w", mysql.ErrInvalidConn), nil, 3, 1},
		{"still disconnected", time.Minute, mysql.ErrInvalidConn, mysql.ErrInvalidConn, 3, 0},
		{"parent expires during backoff", 5100 * time.Millisecond, mysql.ErrInvalidConn, nil, 2, 0},
		{"query error", time.Minute, errors.New("query failed"), nil, 2, 0},
		{"second timeout", time.Minute, context.DeadlineExceeded, nil, 2, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithTimeout(context.Background(), tc.timeout)
				defer cancel()
				st := &stalledExpiryRead{fakeStore: &fakeStore{
					firstListErr: tc.secondErr, listErr: tc.finalErr,
					expired: []*store.Request{{
						ID: "one", Status: store.StatusApproved, Files: []store.File{{ShareID: "share-1"}},
					}},
				}}
				revoker, notifier := &fakeRevoker{}, &fakeNotifier{}
				s := NewSweeper(st, revoker, nil)
				s.Notifier = notifier
				start := time.Now()
				s.sweep(ctx)
				if st.calls != tc.calls || len(st.transitions) != tc.actions ||
					len(revoker.shares) != tc.actions || len(notifier.requests) != tc.actions {
					t.Fatalf("reads=%d transitions=%v revocations=%v notifications=%v",
						st.calls, st.transitions, revoker.shares, notifier.requests)
				}
				elapsed := time.Since(start)
				if elapsed > tc.timeout || elapsed > 10*time.Second || (st.calls == 3 && elapsed <= 5*time.Second) {
					t.Fatalf("unexpected read duration %s", elapsed)
				}
			})
		})
	}
}

func TestSweepFinalReadSharesOriginalDeadline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		st := &stalledExpiryRead{
			fakeStore:  &fakeStore{firstListErr: mysql.ErrInvalidConn},
			stallFinal: true,
		}
		start := time.Now()
		var buf bytes.Buffer
		NewSweeper(st, nil, log.New(&buf, "", 0)).sweep(context.Background())
		if st.calls != 3 || time.Since(start) != 10*time.Second || !strings.Contains(buf.String(), "reason=timeout") {
			t.Fatalf("reads=%d duration=%s log=%q", st.calls, time.Since(start), buf.String())
		}
	})
}
