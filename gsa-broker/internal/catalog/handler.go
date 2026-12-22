// Package catalog serves the browser's read-only GSA build source directory.
package catalog

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	"github.com/coreos/go-oidc/v3/oidc"
)

const Path = "/web/api/gsa/build-sources"
const tokenHeader = "X-EE-Portal-ID-Token"
const maxObservationAge = 3 * time.Minute

// GoogleSubject verifies the Portal's signed Google ID token independently of
// Gateway headers. The subject remains stable if a user's email changes.
func GoogleSubject(ctx context.Context, audience string) func(context.Context, string) (string, error) {
	ctx = oidc.ClientContext(ctx, &http.Client{Timeout: 5 * time.Second})
	keys := oidc.NewRemoteKeySet(ctx, "https://www.googleapis.com/oauth2/v3/certs")
	verifier := oidc.NewVerifier("https://accounts.google.com", keys, &oidc.Config{ClientID: audience})
	return func(ctx context.Context, raw string) (string, error) {
		token, err := verifier.Verify(ctx, raw)
		if err != nil {
			return "", err
		}
		var claims struct {
			HostedDomain  string `json:"hd"`
			EmailVerified bool   `json:"email_verified"`
		}
		if err := token.Claims(&claims); err != nil || claims.HostedDomain != "pingcap.com" ||
			!claims.EmailVerified || token.Subject == "" {
			return "", errors.New("workspace_identity_required")
		}
		return token.Subject, nil
	}
}

type Options struct {
	ConfigFile    string
	LedgerFile    string
	VerifySubject func(context.Context, string) (string, error)
	Now           func() time.Time
}

type repository struct {
	Repository  string `json:"repository"`
	Upstream    string `json:"upstream"`
	PullNumbers []int  `json:"pullNumbers"`
}

func NewHandler(opts Options) http.Handler {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	slots := make(chan struct{}, 4)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if r.URL.Path != Path {
			http.NotFound(w, r)
			return
		}
		if r.Method != http.MethodGet {
			w.Header().Set("Allow", http.MethodGet)
			http.Error(w, http.StatusText(http.StatusMethodNotAllowed), http.StatusMethodNotAllowed)
			return
		}
		raw := r.Header.Values(tokenHeader)
		if len(raw) != 1 || raw[0] == "" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		subject, err := opts.VerifySubject(r.Context(), raw[0])
		if err != nil || subject == "" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		cfg, err := onboarding.LoadConfig(opts.ConfigFile)
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		allowed := cfg.CatalogReaders[subject]
		if len(allowed) == 0 {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		data, err := os.ReadFile(opts.LedgerFile)
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		snapshot, err := onboarding.DecodeLedger(data)
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(struct {
			Repositories []repository `json:"repositories"`
		}{buildSources(snapshot, cfg, allowed, opts.Now())})
	})
}

func fresh(now, observed time.Time) bool {
	return !observed.IsZero() && !observed.After(now) && now.Sub(observed) <= maxObservationAge
}

func buildSources(snapshot onboarding.Ledger, cfg onboarding.Config, allowed []string, now time.Time) []repository {
	result := []repository{}
	for _, observation := range snapshot.Catalog {
		record := snapshot.Records[observation.OperationID]
		if record == nil || record.State != onboarding.AccessReady || record.BotID != cfg.BotID ||
			record.Reason != "" || !fresh(now, record.VerifiedAt) || !fresh(now, observation.ObservedAt) {
			continue
		}
		reg := record.Registration
		if !slices.Contains(allowed, reg.Upstream) ||
			!strings.EqualFold(reg.Fork, reg.Upstream+"-"+reg.GHSA) {
			continue
		}
		current, ok := snapshot.ResolveSource(cfg, reg.Fork, now)
		if !ok || current.OperationID != reg.OperationID {
			continue
		}
		var pulls []int
		for _, pull := range observation.Pulls {
			if pull.State == "open" && pull.ForkHead && pull.Number > 0 {
				pulls = append(pulls, pull.Number)
			}
		}
		if len(pulls) > 0 {
			slices.Sort(pulls)
			result = append(result, repository{reg.Fork, reg.Upstream, slices.Compact(pulls)})
		}
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Repository < result[j].Repository })
	return result
}
