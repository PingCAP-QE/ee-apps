// Package credentials provides the internal, authenticated source credential
// endpoint. Registration and collaborator control remain owned by onboarding.
package credentials

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/onboarding"
	api "github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/gen/credential"
	"github.com/PingCAP-QE/ee-apps/gsa-broker/internal/service/gen/http/credential/server"
	"github.com/go-chi/chi/v5"
	goahttp "goa.design/goa/v3/http"
)

// ReadinessMaxAge expires controller checks; the listener leaves two thirds
// of that window for reconciliation and upstream request latency.
const ReadinessMaxAge = 3 * time.Minute
const MaxReconcileInterval = ReadinessMaxAge / 3

// ErrUnavailable distinguishes dependency outages from rejected identities.
// It is sanitized and must not wrap upstream bodies or credentials.
var ErrUnavailable = errors.New("credential_dependency_unavailable")

var errSourceDenied = errors.New("source_not_authorized")

type Identity struct {
	Namespace      string `json:"namespace"`
	ServiceAccount string `json:"service_account"`
}
type Policy struct {
	Relay   Identity   `json:"relay"`
	Callers []Identity `json:"callers"`
}
type Reviewer interface {
	Review(context.Context, string) (Identity, error)
}
type Source interface {
	Identity(context.Context) (onboarding.User, error)
	Repo(context.Context, string) (onboarding.Repository, error)
	Advisory(context.Context, onboarding.Registration) (onboarding.Advisory, error)
}
type Options struct {
	SnapshotGuard                      sync.Locker
	ConfigFile, LedgerFile, PolicyFile string
	Reviewer                           Reviewer
	NewSource                          func(string) Source
	Now                                func() time.Time
}

type service struct{ opts Options }

type exchangeScopeKey struct{}

type exchangeScope struct{ unlock func() }

const failureCode = "credential_unavailable"

func NewHandler(opts Options) http.Handler {
	if opts.Now == nil {
		opts.Now = time.Now
	}
	if opts.NewSource == nil {
		opts.NewSource = func(token string) Source { return onboarding.NewClient(token) }
	}
	mux := goahttp.NewMuxer()
	mux.Use(credentialHeaders)
	endpoints := api.NewEndpoints(&service{opts: opts})
	srv := server.New(endpoints, mux, requestDecoder, responseEncoder, nil, formatError)
	srv.Exchange = authorize(opts, srv.Exchange)
	server.Mount(mux, srv)
	router := mux.(interface {
		NotFound(http.HandlerFunc)
		MethodNotAllowed(http.HandlerFunc)
	})
	notFound := func(w http.ResponseWriter, r *http.Request) {
		deny(w, r, http.StatusNotFound)
	}
	router.NotFound(notFound)
	router.MethodNotAllowed(notFound)
	return mux
}

func credentialHeaders(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Pragma", "no-cache")
		// Accept escaped spelling of static segments, preserving encoded slashes
		// as part of their segment so they cannot introduce a route separator.
		if !strings.Contains(strings.ToLower(r.URL.EscapedPath()), "%2f") {
			chi.RouteContext(r.Context()).RoutePath = r.URL.Path
		}
		next.ServeHTTP(w, r)
	})
}

func authorize(opts Options, next http.Handler) http.Handler {
	// Bound expensive live GitHub/TokenReview operations without storing tokens.
	slots := make(chan struct{}, 4)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			deny(w, r, http.StatusServiceUnavailable)
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 25*time.Second)
		defer cancel()
		policy, err := loadPolicy(opts.PolicyFile)
		if err != nil || opts.Reviewer == nil {
			deny(w, r, http.StatusServiceUnavailable)
			return
		}
		relayToken, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if !ok || relayToken == "" {
			deny(w, r, http.StatusUnauthorized)
			return
		}
		relay, err := opts.Reviewer.Review(ctx, relayToken)
		if err != nil || relay != policy.Relay {
			deny(w, r, dependencyStatus(err, http.StatusUnauthorized))
			return
		}
		caller, err := opts.Reviewer.Review(ctx, r.Header.Get("X-GSA-Caller-Token"))
		if err != nil || !allowed(policy.Callers, caller) {
			deny(w, r, dependencyStatus(err, http.StatusForbidden))
			return
		}
		scope := &exchangeScope{}
		defer func() {
			if scope.unlock != nil {
				scope.unlock()
			}
		}()
		r = r.WithContext(context.WithValue(ctx, exchangeScopeKey{}, scope))
		r.Body = http.MaxBytesReader(w, r.Body, 4096)
		next.ServeHTTP(w, r)
	})
}

func requestDecoder(r *http.Request) goahttp.Decoder {
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	return goahttp.EncodingFunc(func(body any) error {
		if err := decoder.Decode(body); err != nil {
			return err
		}
		if decoder.Decode(new(any)) != io.EOF {
			return errors.New("invalid_credential_payload")
		}
		return nil
	})
}

func responseEncoder(ctx context.Context, w http.ResponseWriter) goahttp.Encoder {
	if ctx.Value(goahttp.ContentTypeKey) == nil {
		ctx = context.WithValue(ctx, goahttp.ContentTypeKey, "application/json")
	}
	encoder := goahttp.ResponseEncoder(ctx, w)
	return goahttp.EncodingFunc(func(body any) error {
		if _, ok := body.(*server.ExchangeResponseBody); ok {
			return encoder.Encode(body)
		}
		data, err := json.Marshal(body)
		if err != nil {
			return err
		}
		_, err = w.Write(data)
		return err
	})
}

// The unnamed error uses Goa's default error encoder with the legacy body.
type errorResponse struct {
	Code   string `json:"error"`
	status int
}

func (r errorResponse) StatusCode() int { return r.status }

func (r errorResponse) Error() string { return r.Code }

func formatError(ctx context.Context, err error) goahttp.Statuser {
	var response errorResponse
	if errors.As(err, &response) {
		return response
	}
	return errorResponse{Code: failureCode, status: goahttp.NewErrorResponse(ctx, err).StatusCode()}
}

func deny(w http.ResponseWriter, r *http.Request, status int) {
	encodeError := goahttp.ErrorEncoder(responseEncoder, formatError)
	_ = encodeError(r.Context(), w, errorResponse{Code: failureCode, status: status})
}

func (s *service) Health(context.Context) (*api.HealthResult, error) {
	return &api.HealthResult{Status: "ok"}, nil
}

func (s *service) Exchange(ctx context.Context, payload *api.ExchangePayload) (*api.ExchangeResult, error) {
	scope, _ := ctx.Value(exchangeScopeKey{}).(*exchangeScope)
	if scope == nil {
		return nil, errorResponse{Code: failureCode, status: http.StatusUnauthorized}
	}
	opts := s.opts
	cfg, reg, token, err := readyRegistration(opts, payload.Repo)
	if err != nil {
		return nil, exchangeError(err)
	}
	if err := verifySource(ctx, opts.NewSource(token), cfg.BotID, reg); err != nil {
		return nil, exchangeError(err)
	}
	// Hold the final snapshot guard until the response is written. A concurrent
	// revocation or token rotation must not reuse the approval checked above.
	if opts.SnapshotGuard != nil {
		opts.SnapshotGuard.Lock()
		scope.unlock = opts.SnapshotGuard.Unlock
	}
	latest, latestReg, currentToken, err := readyRegistration(opts, payload.Repo)
	if err != nil || latest.BotID != cfg.BotID || latest.SourceTokenFile != cfg.SourceTokenFile || latestReg.Fingerprint() != reg.Fingerprint() || currentToken != token {
		return nil, exchangeError(err)
	}
	return &api.ExchangeResult{Token: token, Source: "gsa"}, nil
}

func exchangeError(err error) error {
	return errorResponse{Code: failureCode, status: dependencyStatus(err, http.StatusForbidden)}
}

func loadPolicy(path string) (Policy, error) {
	var p Policy
	data, err := os.ReadFile(path)
	if err != nil {
		return p, err
	}
	d := json.NewDecoder(strings.NewReader(string(data)))
	d.DisallowUnknownFields()
	if d.Decode(&p) != nil || d.Decode(new(any)) != io.EOF || p.Relay.Namespace == "" || p.Relay.ServiceAccount == "" || len(p.Callers) == 0 {
		return p, errors.New("invalid_policy")
	}
	for _, c := range p.Callers {
		if c.Namespace == "" || c.ServiceAccount == "" || c == p.Relay {
			return p, errors.New("invalid_policy")
		}
	}
	return p, nil
}

func allowed(callers []Identity, caller Identity) bool {
	for _, c := range callers {
		if c == caller {
			return true
		}
	}
	return false
}

func readyRegistration(opts Options, repo string) (onboarding.Config, onboarding.Registration, string, error) {
	fail := errors.New("registration_not_ready")
	cfg, err := onboarding.LoadConfig(opts.ConfigFile)
	if err != nil {
		return cfg, onboarding.Registration{}, "", fail
	}
	now := opts.Now()
	info, err := os.Lstat(opts.LedgerFile)
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return cfg, onboarding.Registration{}, "", fail
	}
	data, err := os.ReadFile(opts.LedgerFile)
	snapshot, decodeErr := onboarding.DecodeLedger(data)
	if err != nil || decodeErr != nil {
		return cfg, onboarding.Registration{}, "", fail
	}
	reg, ok := snapshot.ResolveSource(cfg, repo, now)
	if !ok {
		return cfg, reg, "", fail
	}
	record := snapshot.Records[reg.OperationID]
	if record == nil || record.State != onboarding.AccessReady || record.Reason != "" || record.BotID != cfg.BotID || record.Fingerprint != reg.Fingerprint() || record.Registration.Fingerprint() != reg.Fingerprint() || record.VerifiedAt.IsZero() || record.VerifiedAt.After(now.Add(30*time.Second)) || now.Sub(record.VerifiedAt) > ReadinessMaxAge {
		return cfg, reg, "", fail
	}
	token, err := onboarding.ReadToken(cfg.SourceTokenFile)
	if err != nil {
		return cfg, reg, "", ErrUnavailable
	}
	if record.SourceCredentialFingerprint == "" || record.SourceCredentialFingerprint != onboarding.CredentialFingerprint(token) {
		return cfg, reg, "", fail
	}
	return cfg, reg, token, nil
}

// dependencyError preserves availability failures without leaking upstream data.
func dependencyError(err error) error {
	var api *onboarding.APIError
	if errors.As(err, &api) && api.RetryAt.IsZero() && (api.Status == 401 || api.Status == 403 || api.Status == 404) {
		return errSourceDenied
	}
	return ErrUnavailable
}

func dependencyStatus(err error, deniedStatus int) int {
	if errors.Is(err, ErrUnavailable) {
		return http.StatusServiceUnavailable
	}
	return deniedStatus
}

func verifySource(ctx context.Context, source Source, botID int64, reg onboarding.Registration) error {
	u, err := source.Identity(ctx)
	if err != nil {
		return dependencyError(err)
	}
	if u.ID != botID {
		return errSourceDenied
	}
	upstream, err := source.Repo(ctx, reg.Upstream)
	if err != nil {
		return dependencyError(err)
	}
	if upstream.ID != reg.UpstreamID || upstream.FullName != reg.Upstream {
		return errSourceDenied
	}
	a, err := source.Advisory(ctx, reg)
	if err != nil {
		return dependencyError(err)
	}
	if a.GHSA != reg.GHSA || a.State != "draft" || a.Fork == nil || a.Fork.ID != reg.ForkID || a.Fork.FullName != reg.Fork || !a.Fork.Private {
		return errSourceDenied
	}
	member := false
	for _, user := range a.Users {
		if user.ID == botID {
			member = true
		}
	}
	if !member {
		return errSourceDenied
	}
	fork, err := source.Repo(ctx, reg.Fork)
	if err != nil {
		return dependencyError(err)
	}
	if fork.ID != reg.ForkID || fork.FullName != reg.Fork || !fork.Private {
		return errSourceDenied
	}
	return nil
}
