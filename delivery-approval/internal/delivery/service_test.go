package delivery

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/dl"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/secure"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

type fakeStore struct {
	req      *store.Request
	delivery store.DeliveryStatus
	attempts int
	class    string
	events   []store.Event
	shareErr error
}

func (f *fakeStore) Ready(context.Context) error                         { return nil }
func (f *fakeStore) CreateRequest(context.Context, *store.Request) error { return nil }
func (f *fakeStore) GetRequest(context.Context, string) (*store.Request, error) {
	if f.req == nil {
		return nil, store.ErrNotFound
	}
	// Database reads return a snapshot; later writes must not mutate it.
	req := *f.req
	req.Files = append([]store.File(nil), f.req.Files...)
	return &req, nil
}
func (f *fakeStore) ListByRequester(context.Context, string, int) ([]*store.Request, error) {
	return nil, nil
}
func (f *fakeStore) CountPendingByRequester(context.Context, string) (int, error) { return 0, nil }
func (f *fakeStore) CountRequestsSince(context.Context, string, time.Time) (int, error) {
	return 0, nil
}
func (f *fakeStore) ListExpired(context.Context, time.Time, int) ([]*store.Request, error) {
	return nil, nil
}
func (f *fakeStore) ListPending(context.Context, int) ([]*store.Request, error) { return nil, nil }
func (f *fakeStore) Transition(context.Context, string, store.Status, store.Status, string, string, time.Time) (bool, error) {
	return false, nil
}
func (f *fakeStore) SetDelivery(_ context.Context, _ string, status store.DeliveryStatus, attempts int, class string) error {
	f.delivery, f.attempts, f.class = status, attempts, class
	return nil
}
func (f *fakeStore) AppendEvent(_ context.Context, event *store.Event) error {
	f.events = append(f.events, *event)
	return nil
}
func (f *fakeStore) SetFileShare(_ context.Context, fileID string, pin store.SharePin) error {
	if f.shareErr != nil {
		return f.shareErr
	}
	for i := range f.req.Files {
		if f.req.Files[i].ID == fileID {
			f.req.Files[i].ShareID = pin.ShareID
			f.req.Files[i].DownloadURLCiphertext = pin.DownloadURLCiphertext
			f.req.Files[i].BlobDigest = pin.BlobDigest
			f.req.Files[i].BlobSize = pin.BlobSize
			return nil
		}
	}
	return errors.New("file not found")
}
func (f *fakeStore) SaveFileCiphertext(context.Context, string, []byte) error { return nil }
func (f *fakeStore) ClearFileCiphertext(_ context.Context, fileID string) error {
	for i := range f.req.Files {
		if f.req.Files[i].ID == fileID {
			f.req.Files[i].DownloadURLCiphertext = nil
		}
	}
	return nil
}
func (f *fakeStore) MarkFileDelivered(_ context.Context, fileID string, at time.Time) error {
	for i := range f.req.Files {
		if f.req.Files[i].ID == fileID {
			f.req.Files[i].DownloadURLCiphertext = nil
			f.req.Files[i].DeliveredAt = &at
		}
	}
	return nil
}
func (f *fakeStore) SaveApprovalCards(context.Context, string, []store.ApprovalCard) error {
	return nil
}

func (f *fakeStore) ListApprovalCards(context.Context, string) ([]store.ApprovalCard, error) {
	return nil, nil
}

func (f *fakeStore) Close() error { return nil }

type fakeIssuer struct {
	issues     []dl.IssueRequest
	revokes    []string
	failOn     string
	noArtifact bool
	blobDigest string
}

func (f *fakeIssuer) Issue(_ context.Context, req dl.IssueRequest) (*dl.Share, error) {
	f.issues = append(f.issues, req)
	if req.File == f.failOn {
		return nil, errors.New("issue failed")
	}
	share := &dl.Share{
		ID:          "share-" + req.File,
		DownloadURL: "https://dl.example.com/d/" + req.File,
	}
	if !f.noArtifact {
		sum := sha256.Sum256([]byte(req.File))
		digest := "sha256:" + hex.EncodeToString(sum[:])
		if f.blobDigest != "" {
			digest = f.blobDigest
		}
		share.Artifact = &dl.Artifact{
			Repository:     req.Repository,
			SourceTag:      req.Tag,
			Filename:       req.File,
			ManifestDigest: "sha256:" + strings.Repeat("1", 64),
			BlobDigest:     digest,
			Size:           2048,
		}
	}
	return share, nil
}

// issueDigest is the blob digest fakeIssuer pins for a file.
func issueDigest(file string) string {
	sum := sha256.Sum256([]byte(file))
	return hex.EncodeToString(sum[:])
}
func (f *fakeIssuer) Revoke(_ context.Context, shareID string) error {
	f.revokes = append(f.revokes, shareID)
	return nil
}

type fakeNotifier struct {
	links          []Link
	failures       int
	calls          int
	failureClasses []string
}

func (f *fakeNotifier) NotifyFailure(_ context.Context, _ *store.Request, class string) error {
	f.failureClasses = append(f.failureClasses, class)
	return nil
}

func (f *fakeNotifier) Notify(_ context.Context, _ *store.Request, links []Link) error {
	f.calls++
	if len(links) == 0 {
		return errors.New("no links")
	}
	if f.calls <= f.failures {
		return errors.New("lark unavailable")
	}
	f.links = append([]Link(nil), links...)
	return nil
}

func testSealer(t *testing.T) *secure.Sealer {
	t.Helper()
	key := make([]byte, 32)
	for i := range key {
		key[i] = byte(i)
	}
	s, err := secure.New(key)
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func approvedRequest() *store.Request {
	now := time.Now().UTC()
	return &store.Request{
		ID: "req-1", RequesterEmail: "requester@example.com", Status: store.StatusApproved,
		CreatedAt: now, ExpiresAt: now.Add(time.Hour), DeliveryStatus: store.DeliveryPending,
		Files: []store.File{
			{ID: "file-1", Repository: "r.example.com/a", Tag: "v1", Filename: "a.tar.gz"},
			{ID: "file-2", Repository: "r.example.com/a", Tag: "v1", Filename: "b.tar.gz"},
		},
	}
}

func newService(t *testing.T, st *fakeStore, issuer *fakeIssuer, notifier *fakeNotifier) *Service {
	t.Helper()
	s := New(st, issuer, testSealer(t), notifier, nil)
	s.Sleep = func(time.Duration) {}
	return s
}

func TestDeliverSuccess(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	issuer := &fakeIssuer{}
	notifier := &fakeNotifier{}
	s := newService(t, st, issuer, notifier)

	if err := s.Deliver(context.Background(), st.req.ID); err != nil {
		t.Fatal(err)
	}
	if len(issuer.issues) != 2 || issuer.issues[0].ExpiresInSeconds <= 0 {
		t.Fatalf("issues = %+v", issuer.issues)
	}
	if len(notifier.links) != 2 || !strings.Contains(notifier.links[0].URL, "https://dl.example.com/d/") {
		t.Fatalf("links = %+v", notifier.links)
	}
	if st.delivery != store.DeliveryDelivered || st.attempts != 1 {
		t.Fatalf("delivery = %s attempts=%d", st.delivery, st.attempts)
	}
	for _, f := range st.req.Files {
		if f.ShareID == "" || len(f.DownloadURLCiphertext) != 0 {
			t.Fatalf("file not finalized: %+v", f)
		}
		if f.DeliveredAt == nil {
			t.Fatalf("file delivery time not recorded: %+v", f)
		}
		if want := "sha256:" + issueDigest(f.Filename); f.BlobDigest != want || f.BlobSize != 2048 {
			t.Fatalf("pinned digest for %s = %q, %d; want %q, 2048", f.Filename, f.BlobDigest, f.BlobSize, want)
		}
	}
	for _, link := range notifier.links {
		if want := issueDigest(link.File.Filename); link.DigestHex != want {
			t.Fatalf("link digest for %s = %q, want %q", link.File.Filename, link.DigestHex, want)
		}
	}
	if len(st.events) != 3 || st.events[0].Action != "issued" || st.events[2].Action != "delivered" {
		t.Fatalf("events = %+v", st.events)
	}
}

func TestDeliverIssueFailureRevokesIssuedShares(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	issuer := &fakeIssuer{failOn: "b.tar.gz"}
	notifier := &fakeNotifier{}
	s := newService(t, st, issuer, notifier)

	if err := s.Deliver(context.Background(), st.req.ID); err == nil {
		t.Fatal("expected issue failure")
	}
	if len(issuer.revokes) != 1 || issuer.revokes[0] != "share-a.tar.gz" {
		t.Fatalf("revokes = %v", issuer.revokes)
	}
	if st.delivery != store.DeliveryFailed || st.class != "issue_failed" {
		t.Fatalf("delivery = %s class=%s", st.delivery, st.class)
	}
	if len(notifier.links) != 0 {
		t.Fatal("notifier called after issue failure")
	}
	if len(notifier.failureClasses) != 1 || notifier.failureClasses[0] != "issue_failed" {
		t.Fatalf("failure classes = %v", notifier.failureClasses)
	}
}

func TestDeliverNotifyRetriesThenFails(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	issuer := &fakeIssuer{}
	notifier := &fakeNotifier{failures: 99}
	s := newService(t, st, issuer, notifier)

	if err := s.Deliver(context.Background(), st.req.ID); err == nil {
		t.Fatal("expected notify failure")
	}
	if notifier.calls != 5 {
		t.Fatalf("notify calls = %d, want 5", notifier.calls)
	}
	if len(issuer.revokes) != 2 {
		t.Fatalf("revokes = %v", issuer.revokes)
	}
	if st.delivery != store.DeliveryFailed || st.class != "notify_failed" {
		t.Fatalf("delivery = %s class=%s", st.delivery, st.class)
	}
}

func TestDeliverRequiresApproved(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	st.req.Status = store.StatusPending
	s := newService(t, st, &fakeIssuer{}, &fakeNotifier{})
	if !errors.Is(s.Deliver(context.Background(), st.req.ID), ErrNotApproved) {
		t.Fatal("pending request delivered")
	}
}

func TestDeliverExistingShareSkipsIssue(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	sealer := testSealer(t)
	sealed, err := sealer.Seal("https://dl.example.com/d/existing")
	if err != nil {
		t.Fatal(err)
	}
	st.req.Files[0].ShareID = "share-existing"
	st.req.Files[0].DownloadURLCiphertext = sealed
	st.req.Files[0].BlobDigest = "sha256:" + issueDigest("a.tar.gz")
	st.req.Files[0].BlobSize = 2048
	issuer := &fakeIssuer{}
	notifier := &fakeNotifier{}
	s := New(st, issuer, sealer, notifier, nil)
	s.Sleep = func(time.Duration) {}

	if err := s.Deliver(context.Background(), st.req.ID); err != nil {
		t.Fatal(err)
	}
	if len(issuer.issues) != 1 || issuer.issues[0].File != "b.tar.gz" {
		t.Fatalf("issues = %+v", issuer.issues)
	}
	if len(notifier.links) != 2 {
		t.Fatalf("links = %+v", notifier.links)
	}
	// The file recovered from the database keeps its stored checksum; the
	// freshly issued one gets the digest from the dl response.
	if want := issueDigest("a.tar.gz"); notifier.links[0].DigestHex != want {
		t.Fatalf("recovered digest = %q, want %q", notifier.links[0].DigestHex, want)
	}
	if want := issueDigest("b.tar.gz"); notifier.links[1].DigestHex != want {
		t.Fatalf("issued digest = %q, want %q", notifier.links[1].DigestHex, want)
	}
	if len(notifier.links) != 2 || notifier.links[0].URL != "https://dl.example.com/d/existing" {
		t.Fatalf("links = %+v", notifier.links)
	}
}

func TestDeliverMissingSealedURL(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	st.req.Files[0].ShareID = "share-existing"
	s := newService(t, st, &fakeIssuer{}, &fakeNotifier{})
	if !errors.Is(s.Deliver(context.Background(), st.req.ID), ErrSealedURL) {
		t.Fatal("missing ciphertext accepted")
	}
	if st.delivery != store.DeliveryFailed || st.class != "sealed_url_missing" {
		t.Fatalf("delivery = %s class=%s", st.delivery, st.class)
	}
}

func TestDeliverExpired(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	st.req.ExpiresAt = time.Now().UTC().Add(-time.Minute)
	s := newService(t, st, &fakeIssuer{}, &fakeNotifier{})
	if !errors.Is(s.Deliver(context.Background(), st.req.ID), ErrExpired) {
		t.Fatal("expired request delivered")
	}
	if st.delivery != store.DeliveryFailed || st.class != "expired" {
		t.Fatalf("delivery = %s class=%s", st.delivery, st.class)
	}
}

func TestDeliverWithoutNotifier(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	s := New(st, &fakeIssuer{}, testSealer(t), nil, nil)
	s.Sleep = func(time.Duration) {}
	if !errors.Is(s.Deliver(context.Background(), st.req.ID), ErrNotifierUnavailable) {
		t.Fatal("missing notifier accepted")
	}
	if st.delivery != store.DeliveryFailed || st.class != "notifier_unavailable" {
		t.Fatalf("delivery = %s class=%s", st.delivery, st.class)
	}
}

func TestDeliverShareStoreError(t *testing.T) {
	st := &fakeStore{req: approvedRequest(), shareErr: errors.New("db down")}
	issuer := &fakeIssuer{}
	s := newService(t, st, issuer, &fakeNotifier{})
	if err := s.Deliver(context.Background(), st.req.ID); err == nil {
		t.Fatal("store error ignored")
	}
	if len(issuer.revokes) != 1 || issuer.revokes[0] != "share-a.tar.gz" {
		t.Fatalf("revokes = %v", issuer.revokes)
	}
	if st.class != "store_failed" {
		t.Fatalf("class = %s", st.class)
	}
}

func TestZeroNotifyAttemptsClampsToOne(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	notifier := &fakeNotifier{}
	s := New(st, &fakeIssuer{}, testSealer(t), notifier, nil)
	s.NotifyAttempts = 0
	s.Sleep = func(time.Duration) {}
	if err := s.Deliver(context.Background(), st.req.ID); err != nil {
		t.Fatal(err)
	}
	if notifier.calls != 1 {
		t.Fatalf("notify calls = %d, want 1", notifier.calls)
	}
}

func TestDeliverWithoutArtifactDigestStillDelivers(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	issuer := &fakeIssuer{noArtifact: true}
	notifier := &fakeNotifier{}
	s := newService(t, st, issuer, notifier)

	if err := s.Deliver(context.Background(), st.req.ID); err != nil {
		t.Fatal(err)
	}
	if st.delivery != store.DeliveryDelivered {
		t.Fatalf("delivery = %s", st.delivery)
	}
	for _, f := range st.req.Files {
		if f.BlobDigest != "" || f.BlobSize != 0 {
			t.Fatalf("file has a pin without an artifact: %+v", f)
		}
	}
}

func TestDeliverIgnoresNonSHA256Digest(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	issuer := &fakeIssuer{blobDigest: "sha512:" + strings.Repeat("a", 128)}
	notifier := &fakeNotifier{}
	s := newService(t, st, issuer, notifier)

	if err := s.Deliver(context.Background(), st.req.ID); err != nil {
		t.Fatal(err)
	}
	if st.delivery != store.DeliveryDelivered {
		t.Fatalf("delivery = %s", st.delivery)
	}
	for _, f := range st.req.Files {
		if f.BlobDigest != "" {
			t.Fatalf("non-sha256 digest stored: %+v", f)
		}
	}
	for _, link := range notifier.links {
		if link.DigestHex != "" {
			t.Fatalf("non-sha256 digest shown: %+v", link)
		}
	}
}

func TestRevokeWhileRetryingNotification(t *testing.T) {
	st := &fakeStore{req: approvedRequest()}
	issuer, notifier := &fakeIssuer{}, &fakeNotifier{failures: 1}
	svc := newService(t, st, issuer, notifier)
	svc.Sleep = func(time.Duration) { st.req.Status = store.StatusRevoked }
	err := svc.Deliver(context.Background(), st.req.ID)
	if !errors.Is(err, ErrNotApproved) || notifier.calls != 1 || len(issuer.revokes) != 2 || st.delivery != store.DeliveryFailed {
		t.Fatalf("err=%v calls=%d revocations=%d status=%s", err, notifier.calls, len(issuer.revokes), st.delivery)
	}
}
