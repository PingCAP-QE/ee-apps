// Package logauth authenticates log requests independently of the API server
// credential used by the Kubernetes Service proxy.
package logauth

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v5"
)

const (
	Header   = "X-MacBuild-Log-Proof"
	audience = "macbuild-logs"
	lifetime = time.Minute
)

// Grant binds one public key to one namespace and either an agent or a set
// of readable MacBuild UIDs. Roles come exclusively from operator config.
type Grant struct {
	Key       ed25519.PublicKey `json:"publicKey"`
	Namespace string            `json:"namespace"`
	Agent     string            `json:"agent,omitempty"`
	ReadUIDs  []string          `json:"readUIDs,omitempty"`
}

type Keys map[string]Grant

func keyID(key ed25519.PublicKey) string {
	sum := sha256.Sum256(key)
	return hex.EncodeToString(sum[:])
}

func LoadKeys(path string) (Keys, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var grants []Grant
	if err := json.Unmarshal(data, &grants); err != nil {
		return nil, err
	}
	if len(grants) == 0 {
		return nil, errors.New("empty log trust policy")
	}
	keys := make(Keys, len(grants))
	for i, g := range grants {
		if len(g.Key) != ed25519.PublicKeySize || g.Namespace == "" || (g.Agent == "") == (len(g.ReadUIDs) == 0) {
			return nil, fmt.Errorf("invalid log grant at index %d", i)
		}
		for _, uid := range g.ReadUIDs {
			if strings.TrimSpace(uid) == "" || strings.Contains(uid, "*") {
				return nil, fmt.Errorf("expected an exact build UID at grant %d", i)
			}
		}
		id := keyID(g.Key)
		if _, ok := keys[id]; ok {
			return nil, errors.New("duplicate log public key")
		}
		keys[id] = g
	}
	return keys, nil
}

type Signer struct {
	Key     ed25519.PrivateKey
	UID     string
	Attempt int32
}

func LoadSigner(path string) (Signer, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Signer{}, err
	}
	key, err := jwt.ParseEdPrivateKeyFromPEM(data)
	if err != nil {
		return Signer{}, err
	}
	private, ok := key.(ed25519.PrivateKey)
	if !ok {
		return Signer{}, errors.New("expected Ed25519 log key")
	}
	return Signer{Key: private}, nil
}

type requestScope struct {
	Method string `json:"method"`
	Path   string `json:"path"`
	Query  string `json:"query"`
	Digest string `json:"digest"`
}

type claims struct {
	jwt.RegisteredClaims
	Scope   requestScope `json:"scope"`
	Attempt int32        `json:"attempt"`
}

func scope(r *http.Request) requestScope {
	// Kubernetes strips the Service proxy prefix and re-encodes the query.
	path := r.URL.Path
	if i := strings.LastIndex(path, "/v1/logs/"); i >= 0 {
		path = path[i:]
	}
	return requestScope{r.Method, path, r.URL.Query().Encode(), r.Header.Get("X-Chunk-SHA256")}
}

// Sign creates a fresh, operation-specific proof for each chunk and retry.
func (s Signer) Sign(r *http.Request, now time.Time) error {
	if len(s.Key) != ed25519.PrivateKeySize {
		return errors.New("missing log signing key")
	}
	token := jwt.NewWithClaims(jwt.SigningMethodEdDSA, claims{
		RegisteredClaims: jwt.RegisteredClaims{
			Audience:  jwt.ClaimStrings{audience},
			Subject:   s.UID,
			ID:        rand.Text(),
			IssuedAt:  jwt.NewNumericDate(now),
			ExpiresAt: jwt.NewNumericDate(now.Add(lifetime)),
		},
		Scope:   scope(r),
		Attempt: s.Attempt,
	})
	token.Header["kid"] = keyID(s.Key.Public().(ed25519.PublicKey))
	proof, err := token.SignedString(s.Key)
	if err != nil {
		return err
	}
	r.Header.Set(Header, proof)
	return nil
}

var errInvalid = errors.New("invalid log proof")

func (keys Keys) Verify(r *http.Request, now time.Time) (Grant, string, int32, error) {
	if r.Method == http.MethodPut && r.Header.Get("X-Chunk-SHA256") == "" {
		return Grant{}, "", 0, errInvalid
	}
	values := r.Header.Values(Header)
	if len(values) != 1 || len(values[0]) > 4096 {
		return Grant{}, "", 0, errInvalid
	}
	var grant Grant
	var c claims
	token, err := jwt.ParseWithClaims(values[0], &c, func(t *jwt.Token) (any, error) {
		id, _ := t.Header["kid"].(string)
		var ok bool
		grant, ok = keys[id]
		if !ok {
			return nil, errInvalid
		}
		return grant.Key, nil
	}, jwt.WithStrictDecoding(), jwt.WithValidMethods([]string{"EdDSA"}), jwt.WithAudience(audience), jwt.WithIssuedAt(),
		jwt.WithExpirationRequired(), jwt.WithTimeFunc(func() time.Time { return now }))
	if err != nil || !token.Valid || c.IssuedAt == nil || c.ID == "" ||
		c.ExpiresAt.Sub(c.IssuedAt.Time) > lifetime || c.Scope != scope(r) {
		return Grant{}, "", 0, errInvalid
	}
	return grant, c.Subject, c.Attempt, nil
}

// ReplayGuard is local to the single log server replica. Keep accepted
// proofs for their entire possible validity window. Retries get fresh IDs.
type ReplayGuard struct {
	mu        sync.Mutex
	seen      map[[sha256.Size]byte]time.Time
	nextSweep time.Time
}

func (g *ReplayGuard) Accept(proof string, now time.Time) bool {
	id := sha256.Sum256([]byte(proof))
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.seen == nil {
		g.seen = make(map[[sha256.Size]byte]time.Time)
	}
	if !now.Before(g.nextSweep) {
		for key, end := range g.seen {
			if !now.Before(end) {
				delete(g.seen, key)
			}
		}
		g.nextSweep = now.Add(lifetime)
	}
	if _, ok := g.seen[id]; ok || len(g.seen) >= 65536 {
		return false
	}
	g.seen[id] = now.Add(lifetime)
	return true
}

// NoRedirect keeps proofs on the configured endpoint.
func NoRedirect(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }
