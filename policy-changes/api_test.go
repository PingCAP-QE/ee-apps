package changes

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"

	gsa "github.com/PingCAP-QE/ee-apps/gsa-broker/policychange"
)

const route = "/github-broker/api/v1"

func TestManagement(t *testing.T) {
	q, s, p := setup(t)
	var who Actor
	var ability string
	auth := func(r *http.Request, domain, operation string) (Actor, error) {
		if domain != "github" || ability != operation || who.Subject == "" {
			return Actor{}, ErrDenied
		}
		return who, nil
	}
	do := func(method, path string, body []byte, origin string, code int) []byte {
		t.Helper()
		r := httptest.NewRequest(method, route+path, bytes.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Origin", origin)
		r.Header.Set("Idempotency-Key", key)
		w := httptest.NewRecorder()
		Handler(q, s, auth).ServeHTTP(w, r)
		if w.Code != code || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("%s %s: got %d want %d", method, path, w.Code, code)
		}
		return w.Body.Bytes()
	}
	body, _ := json.Marshal(p)
	ability = "propose"
	do("POST", "/changes", body, Origin, 403)
	who = author
	do("POST", "/changes", body, "https://invalid.test", 403)
	for _, prefix := range []string{`{"author":"fake",`, `{"reason":"other",`, `{"secret":"other",`, `{"target":"tencent",`} {
		do("POST", "/changes", append([]byte(prefix), body[1:]...), Origin, 400)
	}
	ability = "read"
	do("POST", "/changes", body, Origin, 403)
	ability = "propose"
	var c Change
	if json.Unmarshal(do("POST", "/changes", body, Origin, 202), &c) != nil || c.ID == "" {
		t.Fatal("receipt")
	}
	id := "/changes/" + c.ID
	decision, _ := json.Marshal(map[string]string{"digest": c.Digest, "decision": "approve"})
	ability = "review"
	do("POST", id+"/review", decision, Origin, 403)
	do("POST", id+"/publish", decision, Origin, 404)
	who = reviewer
	receipt := do("POST", id+"/review", decision, Origin, 200)
	ability = "propose"
	who = author
	replay := do("POST", "/changes", body, Origin, 202)
	for _, data := range [][]byte{receipt, replay} {
		if bytes.Contains(data, []byte("reviewer")) || bytes.Contains(data, []byte("proposal")) {
			t.Error("protected receipt")
		}
	}
	who = Actor{}
	do("GET", id, nil, "", 403)
	who = author
	ability = "read"
	do("GET", id, nil, "", 200)
	do("GET", "/events", nil, "", 403)
	ability = "audit"
	events := do("GET", "/events?change="+c.ID, nil, "", 200)
	if bytes.Contains(events, []byte("ci/runner")) || !bytes.Contains(events, []byte("approved")) || s.writes != 0 {
		t.Fatal("approval must not write")
	}
	if q.Publish(t.Context(), s, "github", c.ID) != nil {
		t.Fatal("publish")
	}
	c, _ = q.Get("github", c.ID)
	r := Report{Instance: "gcp/a", Version: c.Version, Digest: c.Target, At: time.Now()}
	if err := q.Observe("github", c.ID, 1, []string{"gcp/a", "tencent/b"}, []Report{r}); err != nil {
		t.Fatal(err)
	}
	b := r
	b.Instance = "tencent/b"
	if err := q.Observe("github", c.ID, 2, []string{"gcp/a", "tencent/b"}, []Report{r, b}); err != nil {
		t.Fatal(err)
	}
	failed := b
	failed.Failed = true
	expected := []string{"gcp/a", "tencent/b"}
	if q.Observe("github", c.ID, 4, expected, []Report{r, failed}) != nil || q.Observe("github", c.ID, 3, expected, []Report{r, b}) == nil {
		t.Fatal("out of order")
	}
	if current, err := q.Get("github", c.ID); err != nil || current.Coverage != "partial" {
		t.Fatal("false green")
	}
	events = do("GET", "/events?change="+c.ID, nil, "", 200)
	for _, state := range []string{"published", "partial", "applied"} {
		if !bytes.Contains(events, []byte(state)) {
			t.Fatal(state)
		}
	}
}

type controller struct{ base Base }

func (s *controller) Read(_ context.Context, d string) (Base, error) {
	if d != "gsa" {
		return Base{}, ErrDenied
	}
	return s.base, nil
}
func (s *controller) Commit(_ context.Context, d, v, id string, data []byte) (string, error) {
	if d != "gsa" || v != s.base.Version {
		return "", ErrConflict
	}
	s.base.Raw = data
	s.base.Version = id
	return id, nil
}
func TestGSARecovery(t *testing.T) {
	now := time.Now().UTC()
	const adv = "GHSA-aaaa-bbbb-cccc"
	cfg := []byte(`{"admin_user_id":2,"bot_user_id":1,"source_token_file":"source","invitation_token_file":"invites","admin_token_file":"admin","discovery":[{"upstream":"example/repo","upstream_repo_id":3,"owner":"security","revision":"r1","lease_seconds":3600,"renew_before_seconds":600}],"registrations":[]}`)
	s := &controller{Base{Version: "A", Raw: cfg, Observation: gsa.Observation{At: now, UpstreamID: 3, Advisory: adv}}}
	file := filepath.Join(t.TempDir(), "queue.db")
	q, err := Open(file)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { q.Close() }()
	ctx := t.Context()
	for i, action := range []string{"pause", "resume", "pause", "resume", "revise"} {
		op := gsa.Edit{Upstream: "example/repo", Action: action, Advisory: adv}
		if i == 4 {
			op = gsa.Edit{Upstream: "example/repo", Action: action, Revision: "r2", LeaseSeconds: 1800, RenewBefore: 300}
			s.base.Observation.Advisory = ""
		}
		p := Proposal{BaseVersion: s.base.Version, Reason: "scope fixture", GSA: &op}
		if i == 3 {
			if _, e := q.Propose(ctx, s, "gsa", author, key+s.base.Version, p); e == nil {
				t.Fatal("old pause evidence")
			}
			s.base.Observation.Version = s.base.Version
			if _, e := q.Propose(ctx, s, "gsa", author, key+s.base.Version, p); e == nil {
				t.Fatal("old generation")
			}
			s.base.Observation.Generation = 1
		}
		if i == 1 {
			s.base.Observation.Version = s.base.Version
			if _, e := q.Propose(ctx, s, "gsa", author, key+s.base.Version, p); e == nil {
				t.Fatal("early resume")
			}
			s.base.Observation.Paused = true
			s.base.Observation.Clean = true
		}
		c, e := q.Propose(ctx, s, "gsa", author, key+s.base.Version, p)
		if e != nil {
			t.Fatal(e)
		}
		if _, e = q.Review("gsa", reviewer, c.ID, c.Digest, true); e != nil {
			t.Fatal(e)
		}
		if e = q.Close(); e != nil {
			t.Fatal(e)
		}
		q, err = Open(file)
		if err != nil {
			t.Fatal(err)
		}
		if e = q.Publish(ctx, s, "gsa", c.ID); e != nil {
			t.Fatal(e)
		}
		if i == 1 && !bytes.Contains(s.base.Raw, []byte("resume_generation")) {
			t.Fatal("missing explicit resume")
		}
		ev, e := q.Events("gsa", c.ID)
		if e != nil || len(ev) != 4 {
			t.Fatal("history")
		}
	}
	ev, e := q.Events("github", "")
	if e != nil || len(ev) != 0 {
		t.Fatal("cross-domain audit")
	}
}
