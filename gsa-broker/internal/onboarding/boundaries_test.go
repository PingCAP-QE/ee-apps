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
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/go-github/v93/github"
)

func fixtureClient(t *testing.T, token, baseURL string) *Client {
	t.Helper()
	client, err := newClient(token, &baseURL)
	if err != nil {
		t.Fatal(err)
	}
	return client
}

func TestHTTPClientDoesNotFollowRedirectsOrExposeBodies(t *testing.T) {
	var leaked atomic.Bool
	destination := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { leaked.Store(true); w.WriteHeader(204) }))
	defer destination.Close()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			t.Error("wrong credential")
		}
		if r.Header.Get("X-GitHub-Api-Version") != "2026-03-10" {
			t.Error("API version not pinned")
		}
		if r.URL.Path == "/user" {
			http.Redirect(w, r, destination.URL, 302)
			return
		}
		w.Header().Set("Retry-After", "60")
		w.WriteHeader(429)
		fmt.Fprint(w, `{"message":"private response with test-token"}`)
	}))
	defer server.Close()
	client := fixtureClient(t, "test-token", server.URL)
	if _, err := client.Identity(context.Background()); err == nil || leaked.Load() {
		t.Fatal("redirect followed")
	}
	_, err := client.Repo(context.Background(), "org/limited")
	var api *APIError
	if !errors.As(err, &api) || api.Status != 429 || !api.RetryAt.After(time.Now()) || strings.Contains(err.Error(), "test-token") {
		t.Fatal("unsafe rate-limit error")
	}
}

func TestHTTPInvitationPaginationAndEmptyWithdrawal(t *testing.T) {
	pages := 0
	withdrawal := false
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "PATCH" {
			var payload map[string]json.RawMessage
			if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
				t.Fatal(err)
			}
			withdrawal = len(payload) == 1 && string(payload["collaborating_users"]) == "[]"
			fmt.Fprint(w, `{}`)
			return
		}
		pages++
		if r.URL.Query().Get("page") == "1" {
			batch := make([]Invitation, 100)
			for i := range batch {
				batch[i].ID = int64(i + 1)
			}
			json.NewEncoder(w).Encode(batch)
		} else {
			fmt.Fprint(w, `[{"id":101}]`)
		}
	}))
	defer server.Close()
	client := fixtureClient(t, "test-token", server.URL)
	items, err := client.Invitations(context.Background())
	if err != nil || len(items) != 101 || pages != 2 {
		t.Fatalf("incomplete pagination: %v", err)
	}
	_, err = client.SetUsers(context.Background(), registration(), nil)
	if err != nil || !withdrawal {
		t.Fatal("empty withdrawal is not an explicit array")
	}
}

func TestStorePersistsPrivatelyAndRejectsSecondWriter(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "ledger")
	store, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	if second, err := OpenStore(dir); err == nil {
		second.Close()
		t.Fatal("second writer acquired ledger")
	}
	r := registration()
	store.Records[r.OperationID] = &Record{Registration: r, Fingerprint: r.Fingerprint(), State: Registered, BotID: 2}
	if err := store.Save(); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(filepath.Join(dir, "ledger.json"))
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatal("ledger permissions not 0600")
	}
	store.Close()
	again, err := OpenStore(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	if !reflect.DeepEqual(store.Records, again.Records) {
		t.Fatal("restart changed ledger")
	}
}

func TestConfigAndCredentialIsolation(t *testing.T) {
	cfg := Config{BotID: 2, AdminID: 1, Registrations: []Registration{registration()}}
	dir := t.TempDir()
	paths := []string{}
	for i := range 3 {
		path := filepath.Join(dir, fmt.Sprint(i))
		os.WriteFile(path, []byte(fmt.Sprint("test-credential-", i)), 0600)
		paths = append(paths, path)
	}
	cfg.AdminTokenFile, cfg.InvitationTokenFile, cfg.SourceTokenFile = paths[0], paths[1], paths[2]
	store, err := OpenStore(filepath.Join(dir, "ledger"))
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	controller, err := NewController(cfg, store)
	if err != nil {
		t.Fatal(err)
	}
	os.WriteFile(cfg.SourceTokenFile, []byte("rotated-source-credential"), 0600)
	rotated, err := NewController(cfg, store)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ids := map[string]int64{"test-credential-0": 1, "test-credential-1": 2, "test-credential-2": 3, "rotated-source-credential": 4}
		id := ids[strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")]
		_ = json.NewEncoder(w).Encode(User{ID: id})
	}))
	defer server.Close()
	for _, tc := range []struct {
		client *Client
		id     int64
	}{
		{controller.Admin.(*Client), 1},
		{controller.Inviter.(*Client), 2},
		{controller.Source.(*Client), 3},
		{rotated.Source.(*Client), 4},
	} {
		sdk, err := tc.client.github.Clone(github.WithURLs(&server.URL, nil))
		if err != nil {
			t.Fatal(err)
		}
		identity, err := (&Client{github: sdk}).Identity(context.Background())
		if err != nil || identity.ID != tc.id {
			t.Fatalf("wrong credential snapshot for fixture ID %d: %v", tc.id, err)
		}
	}
	os.WriteFile(cfg.SourceTokenFile, []byte("test-credential-1"), 0600)
	if _, err := NewController(cfg, store); err == nil {
		t.Fatal("duplicate bot credentials allowed")
	}
	data, _ := json.Marshal(cfg)
	path := filepath.Join(dir, "config.json")
	os.WriteFile(path, data, 0600)
	if _, err := LoadConfig(path); err != nil {
		t.Fatal(err)
	}
	renamed := registration()
	renamed.OperationID = "different-operation"
	renamed.Upstream = "owner/renamed"
	duplicate := cfg
	duplicate.Registrations = append(append([]Registration{}, cfg.Registrations...), renamed)
	if err := duplicate.Validate(); err == nil {
		t.Fatal("repository name change bypassed scope uniqueness")
	}
	for _, bad := range []string{string(data) + " garbage", strings.TrimSuffix(string(data), "}") + `,"bot_user_id":999}`, strings.TrimSuffix(string(data), "}") + `,"unknown":true}`} {
		os.WriteFile(path, []byte(bad), 0600)
		if _, err := LoadConfig(path); err == nil {
			t.Fatal("ambiguous or unknown configuration accepted")
		}
	}
}
