// Package catalog exposes the broker's observed advisory forks.
package catalog

import (
	"context"
	"net/http"
	"net/url"
	"os"
	"path"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	api "github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/gen/catalog"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/gen/http/catalog/server"
	"github.com/go-chi/chi/v5"
	"github.com/go-chi/chi/v5/middleware"
	goahttp "goa.design/goa/v3/http"
	goa "goa.design/goa/v3/pkg"
)

const maxObservationAge = 3 * time.Minute

// The standard Goa error encoder maps a temporary failure to 503, and the
// catalog encoder leaves its body and transport metadata empty.
var errUnavailable = goa.TemporaryError("unavailable", "catalog unavailable")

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
	mux := goahttp.NewMuxer()
	mux.Use(catalogPath)
	mux.Use(middleware.GetHead)
	endpoints := api.NewEndpoints(&service{opts: opts, slots: make(chan struct{}, 4)})
	srv := server.New(endpoints, mux, nil, responseEncoder, nil, goahttp.NewErrorResponse)
	srv.Use(func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "no-store")
			next.ServeHTTP(w, r)
		})
	})
	server.Mount(mux, srv)
	// Goa v3.28 implements its mux with Chi, whose fallback hooks preserve
	// the catalog's plain-text routing errors.
	router := mux.(interface {
		NotFound(http.HandlerFunc)
		MethodNotAllowed(http.HandlerFunc)
	})
	router.NotFound(http.NotFound)
	router.MethodNotAllowed(func(w http.ResponseWriter, r *http.Request) {
		routing := chi.RouteContext(r.Context())
		if !routing.Routes.Match(chi.NewRouteContext(), http.MethodGet, routing.RoutePath) {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Allow", "GET, HEAD")
		http.Error(w, http.StatusText(http.StatusMethodNotAllowed), http.StatusMethodNotAllowed)
	})
	return mux
}

func catalogPath(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		escaped := r.URL.EscapedPath()
		// Retain the catalog's canonical redirects before dispatching to Chi.
		if r.Method != http.MethodConnect {
			clean := path.Clean(escaped)
			if clean != "/" && strings.HasSuffix(escaped, "/") {
				clean += "/"
			}
			if clean != escaped {
				target := url.URL{Path: clean, RawQuery: r.URL.RawQuery}
				http.Redirect(w, r, target.String(), http.StatusTemporaryRedirect)
				return
			}
		}
		// Normalize escapes one segment at a time so encoded separators stay
		// inside their segment and Goa decodes the upstream parameter once.
		segments := strings.Split(escaped, "/")
		for i, segment := range segments {
			decoded, _ := url.PathUnescape(segment) // EscapedPath supplies valid escapes.
			segments[i] = url.PathEscape(decoded)
		}
		chi.RouteContext(r.Context()).RoutePath = strings.Join(segments, "/")
		next.ServeHTTP(w, r)
	})
}

func responseEncoder(ctx context.Context, w http.ResponseWriter) goahttp.Encoder {
	if ctx.Value(goahttp.ContentTypeKey) != nil {
		return goahttp.ResponseEncoder(ctx, w)
	}
	return goahttp.EncodingFunc(func(any) error { return nil })
}

func (s *service) ListAdvisoryForks(_ context.Context, payload *api.ListAdvisoryForksPayload) (*api.ListAdvisoryForksResult, error) {
	select {
	case s.slots <- struct{}{}:
		defer func() { <-s.slots }()
	default:
		return nil, errUnavailable
	}
	cfg, err := onboarding.LoadConfig(s.opts.ConfigFile)
	if err != nil {
		return nil, errUnavailable
	}
	data, err := os.ReadFile(s.opts.LedgerFile)
	if err != nil {
		return nil, errUnavailable
	}
	snapshot, err := onboarding.DecodeLedger(data)
	if err != nil {
		return nil, errUnavailable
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
