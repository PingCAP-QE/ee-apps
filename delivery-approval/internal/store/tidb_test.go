package store

import (
	"context"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/database/ent/requestevent"
)

func testTiDB(t *testing.T) *TiDB {
	t.Helper()
	dsn := os.Getenv("DL_APPROVAL_TEST_TIDB_DSN")
	if dsn == "" {
		t.Skip("set DL_APPROVAL_TEST_TIDB_DSN to a disposable TiDB database")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	st, err := Open(ctx, dsn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = st.Close() })
	if err := st.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	// The CI database is disposable; keep each test independent.
	if _, err := st.client.ApprovalCard.Delete().Exec(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := st.client.RequestEvent.Delete().Exec(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := st.client.RequestFile.Delete().Exec(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := st.client.Request.Delete().Exec(ctx); err != nil {
		t.Fatal(err)
	}
	return st
}

func sampleRequest(requester string) *Request {
	now := time.Now().UTC().Truncate(time.Microsecond)
	return &Request{
		RequesterEmail: requester,
		RequesterSub:   "sub-" + requester,
		Purpose:        "customer-delivery",
		Note:           "customer asked for a build",
		Status:         StatusPending,
		TTLSeconds:     3600,
		CreatedAt:      now,
		ExpiresAt:      now.Add(time.Hour),
		Files: []File{
			{Repository: "us-docker.pkg.dev/pingcap-testing-account/hub/tidb", Tag: "v8.1.0_linux_amd64", Filename: "tidb.tar.gz"},
			{Repository: "us-docker.pkg.dev/pingcap-testing-account/hub/tidb", Tag: "v8.1.0_linux_amd64", Filename: "tikv.tar.gz"},
		},
	}
}

func TestCreateGetAndList(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	req := sampleRequest("requester@example.com")
	if err := st.CreateRequest(ctx, req); err != nil {
		t.Fatal(err)
	}
	if req.ID == "" || len(req.Files) != 2 || req.Files[0].ID == "" {
		t.Fatalf("ids not assigned: %+v", req)
	}

	got, err := st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if got.Status != StatusPending || got.DeliveryStatus != DeliveryPending || len(got.Files) != 2 {
		t.Fatalf("unexpected request: %+v", got)
	}
	if got.Files[0].Filename != "tidb.tar.gz" || got.Files[1].Filename != "tikv.tar.gz" {
		t.Fatalf("unexpected files: %+v", got.Files)
	}

	if n, err := st.CountPendingByRequester(ctx, "requester@example.com"); err != nil || n != 1 {
		t.Fatalf("count pending = %d, err = %v", n, err)
	}
	if n, err := st.CountRequestsSince(ctx, "requester@example.com", time.Now().UTC().Add(-time.Hour)); err != nil || n != 1 {
		t.Fatalf("count recent = %d, err = %v", n, err)
	}
	pending, err := st.ListRequests(ctx, RequestList{Email: "approver@example.com", PendingAt: time.Now(), Limit: 10})
	if err != nil || len(pending) != 1 {
		t.Fatalf("pending = %d, err = %v", len(pending), err)
	}
	mine, err := st.ListRequests(ctx, RequestList{Email: "requester@example.com", Limit: 10})
	if err != nil || len(mine) != 1 {
		t.Fatalf("by requester = %d, err = %v", len(mine), err)
	}
	other, err := st.ListRequests(ctx, RequestList{Email: "other@example.com", Limit: 10})
	if err != nil || len(other) != 0 {
		t.Fatalf("other requester = %d, err = %v", len(other), err)
	}
	if _, err := st.GetRequest(ctx, "missing"); err != ErrNotFound {
		t.Fatalf("missing error = %v", err)
	}
}

func TestListRequestsPagesAfterFiltering(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	stamp := time.Now().UTC().Truncate(time.Microsecond)
	create := func(id, email, subject string, at, expires time.Time) {
		t.Helper()
		req := sampleRequest(email)
		req.ID, req.RequesterSub, req.CreatedAt, req.ExpiresAt = id, subject, at, expires
		if err := st.CreateRequest(ctx, req); err != nil {
			t.Fatal(err)
		}
	}
	const requester = "requester@example.com"
	const approver = "approver@example.com"
	const subject = "approver-subject"
	create("expired", requester, "other", stamp.Add(-2*time.Hour), stamp.Add(-time.Hour))
	create("same-email", approver, "old-subject", stamp.Add(-time.Minute), stamp.Add(time.Hour))
	create("same-subject", "previous@example.com", subject, stamp.Add(-time.Minute), stamp.Add(time.Hour))
	for _, id := range []string{"request-b", "request-a"} {
		create(id, requester, "other", stamp, stamp.Add(time.Hour))
	}
	page := func(list RequestList, want string) *RequestCursor {
		t.Helper()
		rows, err := st.ListRequests(ctx, list)
		if err != nil || len(rows) != 1 || rows[0].ID != want {
			t.Fatalf("want one row %s, got %+v, err %v", want, rows, err)
		}
		return &RequestCursor{CreatedAt: rows[0].CreatedAt, ID: rows[0].ID}
	}
	pending := RequestList{Email: approver, Subject: subject, PendingAt: stamp, Limit: 1}
	pending.After = page(pending, "request-a")
	if changed, err := st.Transition(ctx, "request-a", StatusPending, StatusApproved, approver, "", stamp); err != nil || !changed {
		t.Fatalf("move cursor row out of pending: %v %v", changed, err)
	}
	page(pending, "request-b")
	mine := RequestList{Email: requester, Limit: 1}
	mine.After = page(mine, "request-b")
	mine.After = page(mine, "request-a")
	page(mine, "expired")
}

func TestTransitionIsConditional(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	req := sampleRequest("approver-test@example.com")
	if err := st.CreateRequest(ctx, req); err != nil {
		t.Fatal(err)
	}

	var wg sync.WaitGroup
	results := make(chan bool, 2)
	for i := 0; i < 2; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ok, err := st.Transition(ctx, req.ID, StatusPending, StatusApproved, "approver@example.com", "ok", time.Now().UTC())
			if err != nil {
				t.Errorf("transition: %v", err)
				return
			}
			results <- ok
		}()
	}
	wg.Wait()
	close(results)
	success := 0
	for ok := range results {
		if ok {
			success++
		}
	}
	if success != 1 {
		t.Fatalf("successful transitions = %d, want 1", success)
	}

	got, err := st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if got.Status != StatusApproved || got.ApproverEmail != "approver@example.com" || got.DecidedAt == nil {
		t.Fatalf("unexpected approved request: %+v", got)
	}
	if ok, err := st.Transition(ctx, req.ID, StatusPending, StatusRejected, "approver@example.com", "", time.Now().UTC()); err != nil || ok {
		t.Fatalf("second transition = %v, %v; want false, nil", ok, err)
	}
}

func TestCiphertextAndDelivery(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	req := sampleRequest("delivery-test@example.com")
	if err := st.CreateRequest(ctx, req); err != nil {
		t.Fatal(err)
	}
	fileID := req.Files[0].ID
	if err := st.SaveFileCiphertext(ctx, fileID, []byte("ciphertext")); err != nil {
		t.Fatal(err)
	}
	got, err := st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if string(got.Files[0].DownloadURLCiphertext) != "ciphertext" {
		t.Fatalf("ciphertext = %q", got.Files[0].DownloadURLCiphertext)
	}
	if err := st.ClearFileCiphertext(ctx, fileID); err != nil {
		t.Fatal(err)
	}
	got, err = st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if len(got.Files[0].DownloadURLCiphertext) != 0 {
		t.Fatalf("ciphertext not cleared: %q", got.Files[0].DownloadURLCiphertext)
	}

	delivered := time.Now().UTC().Truncate(time.Microsecond)
	if err := st.MarkFileDelivered(ctx, fileID, delivered); err != nil {
		t.Fatal(err)
	}
	got, err = st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if got.Files[0].DeliveredAt == nil || !got.Files[0].DeliveredAt.Equal(delivered) {
		t.Fatalf("delivered_at = %v, want %v", got.Files[0].DeliveredAt, delivered)
	}
	if len(got.Files[0].DownloadURLCiphertext) != 0 {
		t.Fatalf("ciphertext not cleared by MarkFileDelivered: %q", got.Files[0].DownloadURLCiphertext)
	}
	if got.Files[1].DeliveredAt != nil {
		t.Fatalf("sibling file got a delivery time: %+v", got.Files[1])
	}

	if err := st.SetDelivery(ctx, req.ID, DeliveryDelivered, 1, ""); err != nil {
		t.Fatal(err)
	}
	got, err = st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if got.DeliveryStatus != DeliveryDelivered || got.DeliveryAttempts != 1 {
		t.Fatalf("delivery = %+v", got)
	}

	if err := st.AppendEvent(ctx, &Event{RequestID: req.ID, FileID: fileID, ActorEmail: "approver@example.com", Action: "delivered", Outcome: "ok"}); err != nil {
		t.Fatal(err)
	}
	count, err := st.client.RequestEvent.Query().Count(ctx)
	if err != nil || count != 2 {
		t.Fatalf("events = %d, err = %v", count, err)
	}
}

func TestMigrateIsIdempotent(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	if err := st.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	if err := st.Ready(ctx); err != nil {
		t.Fatal(err)
	}
}

func expiredRequest(requester string, status Status) *Request {
	req := sampleRequest(requester)
	req.Status = status
	req.CreatedAt = time.Now().UTC().Add(-2 * time.Hour).Truncate(time.Microsecond)
	req.ExpiresAt = time.Now().UTC().Add(-time.Hour).Truncate(time.Microsecond)
	req.TTLSeconds = 3600
	return req
}

func TestListExpiredAndTransitionEvent(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	pending := expiredRequest("pending@example.com", StatusPending)
	approved := expiredRequest("approved@example.com", StatusApproved)
	rejected := expiredRequest("rejected@example.com", StatusRejected)
	for _, req := range []*Request{pending, approved, rejected} {
		if err := st.CreateRequest(ctx, req); err != nil {
			t.Fatal(err)
		}
	}
	expired, err := st.ListExpired(ctx, time.Now().UTC(), 10)
	if err != nil {
		t.Fatal(err)
	}
	if len(expired) != 2 {
		t.Fatalf("expired = %d, want 2", len(expired))
	}
	ok, err := st.Transition(ctx, pending.ID, StatusPending, StatusExpired, "", "", time.Now().UTC())
	if err != nil || !ok {
		t.Fatalf("expire pending = %v, %v", ok, err)
	}
	ok, err = st.Transition(ctx, pending.ID, StatusPending, StatusExpired, "", "", time.Now().UTC())
	if err != nil || ok {
		t.Fatalf("second expire = %v, %v; want false, nil", ok, err)
	}
	count, err := st.client.RequestEvent.Query().
		Where(requestevent.RequestIDEQ(pending.ID), requestevent.ActionEQ("expired")).
		Count(ctx)
	if err != nil || count != 1 {
		t.Fatalf("expired events = %d, err = %v", count, err)
	}
}

func TestApprovalCardsRoundTrip(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	req := &Request{
		RequesterEmail: "requester@example.com",
		Status:         StatusPending,
		TTLSeconds:     3600,
		Files:          []File{{Repository: "r.example.com/a", Tag: "v1", Filename: "a.tar.gz"}},
	}
	if err := st.CreateRequest(ctx, req); err != nil {
		t.Fatal(err)
	}
	cards := []ApprovalCard{
		{ApproverEmail: "one@example.com", MessageID: "om-1"},
		{ApproverEmail: "two@example.com", MessageID: "om-2"},
	}
	if err := st.SaveApprovalCards(ctx, req.ID, cards); err != nil {
		t.Fatal(err)
	}
	// A retried notification repeats the same message ids and must not fail.
	if err := st.SaveApprovalCards(ctx, req.ID, cards); err != nil {
		t.Fatalf("duplicate save: %v", err)
	}
	got, err := st.ListApprovalCards(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 2 || got[0].MessageID != "om-1" || got[1].ApproverEmail != "two@example.com" {
		t.Fatalf("cards = %+v", got)
	}
	if got, err := st.ListApprovalCards(ctx, "missing"); err != nil || len(got) != 0 {
		t.Fatalf("missing request = %+v, %v", got, err)
	}
}

func TestSetFileShareRecordsPin(t *testing.T) {
	st := testTiDB(t)
	ctx := context.Background()
	req := sampleRequest("pin-test@example.com")
	if err := st.CreateRequest(ctx, req); err != nil {
		t.Fatal(err)
	}
	digest := "sha256:" + strings.Repeat("ab", 32)
	pin := SharePin{ShareID: "share-1", DownloadURLCiphertext: []byte("sealed"), BlobDigest: digest, BlobSize: 4096}
	if err := st.SetFileShare(ctx, req.Files[0].ID, pin); err != nil {
		t.Fatal(err)
	}
	got, err := st.GetRequest(ctx, req.ID)
	if err != nil {
		t.Fatal(err)
	}
	file := got.Files[0]
	if file.ShareID != "share-1" || string(file.DownloadURLCiphertext) != "sealed" {
		t.Fatalf("share = %+v", file)
	}
	if file.BlobDigest != digest || file.BlobSize != 4096 {
		t.Fatalf("pin = %q, %d; want %q, 4096", file.BlobDigest, file.BlobSize, digest)
	}
	if sibling := got.Files[1]; sibling.BlobDigest != "" || sibling.BlobSize != 0 {
		t.Fatalf("sibling file got a pin: %+v", sibling)
	}
}

func TestApprovalRequiresUnexpiredRequest(t *testing.T) {
	st := testTiDB(t)
	r := sampleRequest("expired@example.com")
	if err := st.CreateRequest(t.Context(), r); err != nil {
		t.Fatal(err)
	}
	if ok, err := st.Transition(t.Context(), r.ID, StatusPending, StatusApproved, "other@example.com", "", r.ExpiresAt); err != nil || ok {
		t.Fatalf("expired approval: %v %v", ok, err)
	}
}
