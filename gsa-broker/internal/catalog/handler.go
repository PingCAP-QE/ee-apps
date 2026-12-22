// Package catalog exposes the broker's read-only GSA build sources.
package catalog

import (
	"encoding/json"
	"net/http"
	"os"
	"regexp"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
)

const maxObservationAge = 3 * time.Minute

var upstreamKey = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}~[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$`)

type Options struct {
	ConfigFile string
	LedgerFile string
	Now        func() time.Time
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
		key := r.PathValue("upstream")
		if !upstreamKey.MatchString(key) {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		upstream := strings.Replace(key, "~", "/", 1)
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		cfg, err := onboarding.LoadConfig(opts.ConfigFile)
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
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
		}{buildSources(snapshot, cfg, upstream, opts.Now())})
	})
}

func fresh(now, observed time.Time) bool {
	return !observed.IsZero() && !observed.After(now) && now.Sub(observed) <= maxObservationAge
}

func buildSources(snapshot onboarding.Ledger, cfg onboarding.Config, upstream string, now time.Time) []repository {
	result := []repository{}
	for _, observation := range snapshot.Catalog {
		record := snapshot.Records[observation.OperationID]
		if record == nil || record.State != onboarding.AccessReady || record.BotID != cfg.BotID ||
			record.Reason != "" || !fresh(now, record.VerifiedAt) || !fresh(now, observation.ObservedAt) {
			continue
		}
		reg := record.Registration
		if !strings.EqualFold(upstream, reg.Upstream) ||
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
