package changes

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"path/filepath"
	"sync"
	"testing"
	"time"

	gh "github.com/PingCAP-QE/ee-apps/github-token-broker/policychange"
	bolt "go.etcd.io/bbolt"
)

const a = "rules:\n- caller: {namespace: ci, service_account: runner}\n  allow:\n  - owner: example\n    repositories: [demo]\n    max_permissions: {contents: read}\n"
const key = "test-idempotency-0001"

var author = Actor{"111", "author@example.test"}
var reviewer = Actor{"222", "reviewer@example.test"}

type source struct {
	sync.Mutex
	base   Base
	writes int
	fail   bool
}

func (s *source) Read(_ context.Context, domain string) (Base, error) {
	s.Lock()
	defer s.Unlock()
	if domain != "github" {
		return Base{}, ErrDenied
	}
	return s.base, nil
}
func (s *source) Commit(_ context.Context, domain, version, id string, b []byte) (string, error) {
	s.Lock()
	defer s.Unlock()
	if domain != "github" || version != s.base.Version {
		return "", ErrConflict
	}
	if s.fail {
		return "", context.DeadlineExceeded
	}
	s.writes++
	s.base.Raw = b
	s.base.Version = id
	return id, nil
}
func setup(t *testing.T) (*Queue, *source, Proposal) {
	t.Helper()
	q, err := Open(filepath.Join(t.TempDir(), "review.db"))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { q.Close() })
	src := &source{base: Base{Version: "A", Raw: []byte(a), Ordinary: func(o, r string) bool { return o == "example" && r == "docs" }}}
	p := Proposal{BaseVersion: "A", Reason: "test scoped grant", GitHub: &gh.Edit{Action: "add", Caller: "ci/runner", Grant: &gh.Grant{Owner: "example", Repositories: []string{"docs"}, MaxPermissions: map[string]string{"contents": "read"}}}}
	return q, src, p
}
func TestReview(t *testing.T) {
	q, s, p := setup(t)
	ctx := t.Context()
	c, e := q.Propose(ctx, s, "github", author, key, p)
	if e != nil || c.Status != "proposed" {
		t.Fatal(c, e)
	}
	again, e := q.Propose(ctx, s, "github", author, key, p)
	if e != nil || again.ID != c.ID {
		t.Fatal(e)
	}
	p.Reason = "other"
	if _, e = q.Propose(ctx, s, "github", author, key, p); !errors.Is(e, ErrConflict) {
		t.Fatal(e)
	}
	if _, e = q.Propose(ctx, s, "gsa", author, key, p); e == nil {
		t.Fatal("cross-domain")
	}
	for _, who := range []Actor{author, {author.Subject, "alias@example.test"}, {"333", author.Email}} {
		if _, e = q.Review("github", who, c.ID, c.Digest, true); !errors.Is(e, ErrDenied) {
			t.Fatal("self review")
		}
	}
	if _, e = q.Review("gsa", reviewer, c.ID, c.Digest, true); e == nil {
		t.Fatal("wrong domain")
	}
	if _, e = q.Review("github", reviewer, c.ID, "tampered", true); e == nil {
		t.Fatal("bad digest")
	}
	if _, e = q.Review("github", reviewer, c.ID, c.Digest, true); e != nil {
		t.Fatal(e)
	}
	if _, e = q.Review("github", reviewer, c.ID, c.Digest, false); e == nil {
		t.Fatal("double review")
	}
	s.base.Version = "C"
	if e = q.Publish(ctx, s, "github", c.ID); !errors.Is(e, ErrConflict) || s.writes != 0 {
		t.Fatal(e)
	}
	p.BaseVersion = "C"
	p.Reason = "rebase scope"
	c, e = q.Propose(ctx, s, "github", author, key+"2", p)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = q.Review("github", reviewer, c.ID, c.Digest, true); e != nil {
		t.Fatal(e)
	}
	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() { _ = q.Publish(ctx, s, "github", c.ID) })
	}
	wg.Wait()
	c, e = q.Get("github", c.ID)
	if e != nil || s.writes != 1 || c.Status != "published" {
		t.Fatal(c.Status, s.writes, e)
	}
	now := time.Now().UTC()
	expected := []string{"gcp/a", "tencent/b"}
	good := Report{Instance: "gcp/a", Version: c.Version, Digest: c.Target, At: now}
	bad := good
	bad.Instance = "tencent/b"
	bad.Failed = true
	for i, tc := range []struct {
		rows []Report
		want string
	}{
		{nil, "published"}, {[]Report{good}, "partial"}, {[]Report{good, bad}, "partial"}, {[]Report{good, good}, "partial"},
	} {
		if got := Coverage(c, expected, tc.rows, now); got != tc.want {
			t.Fatalf("case %d: %s", i, got)
		}
	}
	bad.Failed = false
	if got := Coverage(c, expected, []Report{bad, good}, now); got != "applied" {
		t.Fatal(got)
	}
	if got := Coverage(c, expected, []Report{bad, good}, now.Add(time.Hour)); got == "applied" {
		t.Fatal("stale")
	}
	p.BaseVersion = c.Version
	p.GitHub = &gh.Edit{Action: "revoke", Caller: "ci/runner", Rule: 1, Entry: 2}
	restore, e := q.Propose(ctx, s, "github", author, key+"3", p)
	if e != nil {
		t.Fatal(e)
	}
	if _, e = q.Review("github", reviewer, restore.ID, restore.Digest, true); e != nil {
		t.Fatal(e)
	}
	if e = q.Publish(ctx, s, "github", restore.ID); e != nil || s.writes != 2 || bytes.Contains(s.base.Raw, []byte("docs")) || s.base.Version == c.Version {
		t.Fatal("restore", e)
	}
	ev, e := q.Events("github", "")
	raw, _ := json.Marshal(ev)
	if e != nil || len(ev) < 10 || bytes.Contains(raw, []byte("ci/runner")) || bytes.Contains(raw, []byte(p.Reason)) {
		t.Fatal("audit")
	}
}
func TestTimeoutAndRejection(t *testing.T) {
	q, s, p := setup(t)
	ctx := t.Context()
	for _, accept := range []bool{false, true} {
		c, err := q.Propose(ctx, s, "github", author, key+map[bool]string{true: "1", false: "2"}[accept], p)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = q.Review("github", reviewer, c.ID, c.Digest, accept); err != nil {
			t.Fatal(err)
		}
		s.fail = true
		if q.Publish(ctx, s, "github", c.ID) == nil {
			t.Fatal("unexpected publish")
		}
		c, _ = q.Get("github", c.ID)
		if c.Status != map[bool]string{false: "rejected", true: "uncertain"}[accept] {
			t.Fatal(c.Status)
		}
	}
}

func TestTamperOrUncertain(t *testing.T) {
	for _, tamper := range []bool{true, false} {
		q, s, p := setup(t)
		ctx := t.Context()
		approve := func(k string) Change {
			t.Helper()
			c, err := q.Propose(ctx, s, "github", author, k, p)
			if err != nil {
				t.Fatal(err)
			}
			if _, err = q.Review("github", reviewer, c.ID, c.Digest, true); err != nil {
				t.Fatal(err)
			}
			return c
		}
		c := approve(key)
		if tamper {
			if err := q.db.Update(func(tx *bolt.Tx) error {
				bucket := tx.Bucket([]byte("github"))
				id := []byte(c.ID)
				return bucket.Put(id, bytes.ReplaceAll(bucket.Get(id), []byte("docs"), []byte("other")))
			}); err != nil {
				t.Fatal(err)
			}
			if !errors.Is(q.Publish(ctx, s, "github", c.ID), ErrConflict) {
				t.Fatal("changed proposal")
			}
		} else {
			s.fail = true
			if q.Publish(ctx, s, "github", c.ID) == nil {
				t.Fatal("timed out")
			}
			s.fail = false
			next := approve(key + "other")
			if !errors.Is(q.Publish(ctx, s, "github", next.ID), ErrConflict) {
				t.Fatal("lock lost")
			}
		}
		if s.writes != 0 {
			t.Fatal("unsafe write")
		}
	}
}
