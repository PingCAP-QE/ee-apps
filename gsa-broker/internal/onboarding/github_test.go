package onboarding

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestGitHubClientReconcilesCollaborators(t *testing.T) {
	c, hub := fixture(t)
	r := hub.r
	reset := testNow.Add(time.Minute)
	var mutex sync.Mutex
	var patches int
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		mutex.Lock()
		defer mutex.Unlock()
		role := strings.TrimPrefix(req.Header.Get("Authorization"), "Bearer ")
		if role != "admin" && role != "invite" && role != "source" {
			t.Error("missing role-specific credential")
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		github := fakeGitHub{role, hub}
		ctx := req.Context()
		respond := func(value any, err error) {
			if err != nil {
				var api *APIError
				if errors.As(err, &api) {
					w.WriteHeader(api.Status)
					return
				}
				t.Error(err)
				w.WriteHeader(http.StatusInternalServerError)
				return
			}
			_ = json.NewEncoder(w).Encode(value)
		}
		switch req.Method + " " + req.URL.Path {
		case "GET /user":
			respond(github.Identity(ctx))
		case "GET /repos/" + r.Upstream:
			respond(github.Repo(ctx, r.Upstream))
		case "GET /repos/" + r.Fork:
			respond(github.Repo(ctx, r.Fork))
		case "GET /repos/" + r.Upstream + "/security-advisories/" + r.GHSA:
			respond(github.Advisory(ctx, r))
		case "GET /user/repository_invitations":
			respond(github.Invitations(ctx))
		case "GET /repos/" + r.Fork + "/pulls", "GET /repos/" + r.Fork + "/branches":
			respond([]any{}, github.ProbeRefs(ctx, r.Fork))
		case "PATCH /repos/" + r.Upstream + "/security-advisories/" + r.GHSA:
			var body struct {
				Users []string `json:"collaborating_users"`
			}
			dec := json.NewDecoder(req.Body)
			dec.DisallowUnknownFields()
			if err := dec.Decode(&body); err != nil || body.Users == nil || role != "admin" {
				t.Error("unexpected collaborator update")
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			patches++
			if patches == 1 {
				w.Header().Set("X-RateLimit-Remaining", "0")
				w.Header().Set("X-RateLimit-Reset", strconv.FormatInt(reset.Unix(), 10))
				w.Header().Set("X-GitHub-Request-Id", "limited-write")
				w.WriteHeader(http.StatusForbidden)
				fmt.Fprint(w, `{"message":"private upstream details"}`)
				return
			}
			receipt, err := github.SetUsers(ctx, r, body.Users)
			w.Header().Set("X-GitHub-Request-Id", receipt.RequestID)
			respond(struct{}{}, err)
		case "PATCH /user/repository_invitations/50":
			receipt, err := github.Accept(ctx, 50)
			if err != nil {
				respond(nil, err)
				return
			}
			w.Header().Set("X-GitHub-Request-Id", receipt.RequestID)
			w.WriteHeader(receipt.Status)
		default:
			t.Errorf("unexpected GitHub operation %s %s", req.Method, req.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer server.Close()
	c.Admin = fixtureClient(t, "admin", server.URL)
	c.Inviter = fixtureClient(t, "invite", server.URL)
	c.Source = fixtureClient(t, "source", server.URL)
	ctx := context.Background()
	err := c.ReconcileAll(ctx)
	var api *APIError
	if !errors.As(err, &api) || api.Status != 403 || !api.RetryAt.Equal(reset) || strings.Contains(err.Error(), "private upstream details") {
		t.Fatalf("invalid rate limit result: %v", err)
	}
	record := c.Store.Records[r.OperationID]
	if record.State != Registered || record.ManagedGrant || !record.RetryAt.Equal(reset) {
		t.Fatal("rejected grant was not scheduled for retry")
	}
	if err := c.ReconcileAll(ctx); err != nil {
		t.Fatal(err)
	}
	mutex.Lock()
	waiting := patches == 1 && hub.accepts == 0
	mutex.Unlock()
	if !waiting {
		t.Fatal("controller retried during backoff")
	}
	c.Now = func() time.Time { return reset.Add(time.Second) }
	ready(t, c)
	c.Config.Registrations[0].Enabled = false
	if err := c.ReconcileAll(ctx); err != nil {
		t.Fatal(err)
	}
	mutex.Lock()
	defer mutex.Unlock()
	if patches != 3 || hub.accepts != 1 || hub.accessible || !reflect.DeepEqual(hub.writes, [][]string{{"bot", "maintainer"}, {"maintainer"}}) ||
		record.State != Revoked || record.ManagedGrant {
		t.Fatalf("unexpected collaborator lifecycle: writes=%v attempts=%d accepts=%d state=%s", hub.writes, patches, hub.accepts, record.State)
	}
	for _, expected := range []struct {
		status int
		id     string
	}{{403, "limited-write"}, {200, "grant-request"}, {204, "accept-request"}} {
		found := false
		for _, event := range record.Events {
			found = found || (event.Status == expected.status && event.RequestID == expected.id)
		}
		if !found {
			t.Errorf("missing receipt for %s", expected.id)
		}
	}
}

func TestGitHubClientRateLimitAndResponseBoundaries(t *testing.T) {
	reset := time.Now().Add(time.Minute).UTC().Truncate(time.Second)
	for _, tc := range []struct {
		name, retryAfter, body string
		status                 int
		limited                bool
	}{
		{"authorization denial", "", `{"message":"restricted response"}`, 403, false},
		{"secondary limit HTTP date", reset.Format(http.TimeFormat), `{"message":"restricted response"}`, 403, true},
		{"invalid JSON", "", `{} {}`, 200, false},
		{"empty JSON", "", " \r\n", 200, false},
		{"oversized JSON", "", `{"login":"` + strings.Repeat("a", maxGitHubResponseSize) + `"}`, 200, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				if tc.retryAfter != "" {
					w.Header().Set("Retry-After", tc.retryAfter)
				}
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.body)
			}))
			defer server.Close()
			_, err := fixtureClient(t, "fixture", server.URL).Identity(context.Background())
			var api *APIError
			if err == nil || strings.Contains(err.Error(), "restricted response") {
				t.Fatalf("unsafe result for malformed or rejected request: %v", err)
			}
			if tc.status == 403 && (!errors.As(err, &api) || api.Status != 403 ||
				(tc.limited && !api.RetryAt.Equal(reset)) || (!tc.limited && !api.RetryAt.IsZero())) {
				t.Fatalf("wrong rate limit classification: %v", err)
			}
		})
	}
}
