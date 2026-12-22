// Package catalog exposes the broker's observed advisory forks.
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

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/httpservice"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	api "github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/gen/catalog"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/gen/http/catalog/server"
	goahttp "goa.design/goa/v3/http"
)

const maxObservationAge = 3 * time.Minute

var errUnavailable = errors.New("catalog_unavailable")

type Options struct {
	ConfigFile string
	LedgerFile string
	Now        func() time.Time
}

type service struct {
	opts  Options
	slots chan struct{}
}

func NewHandler(opts Options) http.Handler {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	mux := httpservice.Mux{ServeMux: http.NewServeMux()}
	endpoints := api.NewEndpoints(&service{opts: opts, slots: make(chan struct{}, 4)})
	srv := server.New(endpoints, mux, nil, responseEncoder, nil, nil)
	srv.Use(func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "no-store")
			next.ServeHTTP(httpservice.ResponseWriter{ResponseWriter: w, JSONOnSuccess: true}, r)
		})
	})
	server.Mount(mux, srv)
	return mux
}

func responseEncoder(_ context.Context, w http.ResponseWriter) goahttp.Encoder {
	return goahttp.EncodingFunc(func(body any) error {
		if _, ok := body.(*server.ListAdvisoryForksResponseBody); ok {
			return json.NewEncoder(w).Encode(body)
		}
		return nil // Catalog failures have no response body.
	})
}

func (s *service) ListAdvisoryForks(_ context.Context, payload *api.ListAdvisoryForksPayload) (*api.ListAdvisoryForksResult, error) {
	select {
	case s.slots <- struct{}{}:
		defer func() { <-s.slots }()
	default:
		return nil, api.MakeCatalogUnavailable(errUnavailable)
	}
	cfg, err := onboarding.LoadConfig(s.opts.ConfigFile)
	if err != nil {
		return nil, api.MakeCatalogUnavailable(errUnavailable)
	}
	data, err := os.ReadFile(s.opts.LedgerFile)
	if err != nil {
		return nil, api.MakeCatalogUnavailable(errUnavailable)
	}
	snapshot, err := onboarding.DecodeLedger(data)
	if err != nil {
		return nil, api.MakeCatalogUnavailable(errUnavailable)
	}
	upstream := strings.Replace(payload.Upstream, "~", "/", 1)
	return &api.ListAdvisoryForksResult{Forks: listAdvisoryForks(snapshot, cfg, upstream, s.opts.Now())}, nil
}

func fresh(now, observed time.Time) bool {
	return !observed.IsZero() && !observed.After(now) && now.Sub(observed) <= maxObservationAge
}

func listAdvisoryForks(snapshot onboarding.Ledger, cfg onboarding.Config, upstream string, now time.Time) []*api.AdvisoryFork {
	result := []*api.AdvisoryFork{}
	for _, observation := range snapshot.Catalog {
		record := snapshot.Records[observation.OperationID]
		if record == nil || record.State != onboarding.AccessReady || record.BotID != cfg.BotID ||
			record.Reason != "" || !fresh(now, record.VerifiedAt) || !fresh(now, observation.ObservedAt) {
			continue
		}
		reg := record.Registration
		if !strings.EqualFold(upstream, reg.Upstream) {
			continue
		}
		current, ok := snapshot.ResolveSource(cfg, reg.Fork, now)
		if !ok || current.OperationID != reg.OperationID {
			continue
		}
		pulls := []int{}
		for _, pull := range observation.Pulls {
			if pull.State == "open" && pull.ForkHead && pull.Number > 0 {
				pulls = append(pulls, pull.Number)
			}
		}
		slices.Sort(pulls)
		result = append(result, &api.AdvisoryFork{
			AdvisoryID: reg.GHSA, Repository: reg.Fork, OpenPullRequestNumbers: slices.Compact(pulls),
		})
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Repository < result[j].Repository })
	return result
}
