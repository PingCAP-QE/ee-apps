package logauth

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestSignedProxyRequest(t *testing.T) {
	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	req := httptest.NewRequest("PUT", "/api/v1/namespaces/infra/services/http:logs:8080/proxy/v1/logs/ns/build?offset=1", nil)
	req.Header.Set("X-Chunk-SHA256", "digest")
	signer := Signer{Key: key, UID: "build-uid", Attempt: 2}
	if err := signer.Sign(req, now); err != nil {
		t.Fatal(err)
	}
	req.URL.Path = "/v1/logs/ns/build"
	keys := Keys{keyID(pub): Grant{Key: pub, Namespace: "ns", Agent: "worker"}}
	grant, uid, attempt, err := keys.Verify(req, now)
	if err != nil || grant.Agent != "worker" || uid != "build-uid" || attempt != 2 {
		t.Fatalf("grant=%v uid=%s attempt=%d err=%v", grant, uid, attempt, err)
	}
	if _, _, _, err := keys.Verify(req, now.Add(2*time.Minute)); err == nil {
		t.Fatal("expired proof accepted")
	}
	if _, _, _, err := Keys(nil).Verify(req, now); err == nil {
		t.Fatal("unknown key accepted")
	}
	for _, change := range []string{"method", "path", "query", "checksum", "duplicate"} {
		altered := req.Clone(t.Context())
		switch change {
		case "method":
			altered.Method = "GET"
		case "path":
			altered.URL.Path = strings.ReplaceAll(req.URL.Path, "build", "other")
		case "query":
			altered.URL.RawQuery = "offset=2"
		case "checksum":
			altered.Header.Del("X-Chunk-SHA256")
		case "duplicate":
			altered.Header.Add(Header, "extra")
		}
		if _, _, _, err := keys.Verify(altered, now); err == nil {
			t.Errorf("accepted modified %s", change)
		}
	}
}

func TestPutProofRequiresDigest(t *testing.T) {
	pub, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	keys := Keys{keyID(pub): Grant{Key: pub, Namespace: "ns", Agent: "worker"}}
	req := httptest.NewRequest("PUT", "/v1/logs/ns/build?offset=0", nil)
	now := time.Now()
	if err := (Signer{Key: key, UID: "uid", Attempt: 1}).Sign(req, now); err != nil {
		t.Fatal(err)
	}
	if _, _, _, err := keys.Verify(req, now); err == nil {
		t.Fatal("accepted PUT without a signed checksum")
	}
}

func TestRejectInvalidGrants(t *testing.T) {
	key, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	worker := Grant{Key: key, Namespace: "ee-cd", Agent: "builder"}
	for _, grants := range [][]Grant{
		nil, {worker, worker},
		{{Key: key, Namespace: "ee-cd"}},
		{{Key: key, Namespace: "ee-cd", Agent: "builder", ReadUIDs: []string{"uid"}}},
		{{Key: key, Agent: "builder"}},
		{{Key: key, Namespace: "ee-cd", ReadUIDs: []string{"*"}}},
		{{Key: []byte("short"), Namespace: "ee-cd", Agent: "builder"}},
	} {
		path := filepath.Join(t.TempDir(), "grants.json")
		data, err := json.Marshal(grants)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, data, 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadKeys(path); err == nil {
			t.Errorf("accepted invalid policy %s", data)
		}
	}
}
