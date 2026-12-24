// Package authz decides whether a request may perform an action.
//
// Authentication also happens at the Gateway (OIDC sessions for browsers, ID tokens
// for machines). What the Gateway cannot see is who is asking inside this
// process: a request that reaches the service directly, from another pod, is
// indistinguishable from one that came through the Gateway unless the Gateway
// asserts the identity. This package therefore keeps the service's own answer
// to "may this principal do this", and fails closed once enforcement is on.
package authz

import (
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/PingCAP-QE/ee-apps/shared/go/identity"
	"github.com/rs/zerolog"
)

// Mode controls whether a mutation decision is enforced or only recorded.
type Mode string

const (
	// ModeOff skips the mutation allowlist for verified callers. It must be written
	// explicitly; an unset mode is not "off".
	ModeOff Mode = "off"
	// ModeObserve allows the request and logs what would have been denied. It
	// is the rollout step: run it in a cluster, check the logs, then enforce.
	ModeObserve Mode = "observe"
	// ModeEnforce denies the request.
	ModeEnforce Mode = "enforce"
)

// ErrModeUnset reports a policy whose mode was never configured. ParseMode
// returns it next to ModeEnforce, so a caller that ignores the error still
// fails closed.
var ErrModeUnset = errors.New("authorization mode is unset")

// ParseMode resolves a configured mode.
//
// Only off, observe and enforce are modes an operator may choose. Every other
// value, including the empty string, returns ModeEnforce together with an
// error: a configuration mistake must not weaken enforcement, so the mode that
// comes back is always safe to use even when the caller ignores the error.
// Configuration validation (config.Authorization.Validate) refuses such a
// revision outright, so an unreadable value never reaches the request path.
func ParseMode(value string) (Mode, error) {
	mode := Mode(strings.ToLower(strings.TrimSpace(value)))
	switch mode {
	case ModeOff, ModeObserve, ModeEnforce:
		return mode, nil
	case "":
		return ModeEnforce, ErrModeUnset
	default:
		return ModeEnforce, fmt.Errorf("unknown authorization mode %q: use %q, %q or %q", value, ModeOff, ModeObserve, ModeEnforce)
	}
}

// Action is the class of operation a request performs.
type Action string

const (
	// ActionRead does not change state.
	ActionRead Action = "read"
	// ActionMutate creates, updates or deletes state.
	ActionMutate Action = "mutate"
)

// Policy is the authorization configuration of the service.
type Policy struct {
	// Mode selects off / observe / enforce. An unset or unrecognised value is
	// read as enforce (see ParseMode): the service must not allow every
	// mutation because a deployment forgot to say what it wants.
	Mode Mode
	// AllowPrincipals lists the principals allowed to mutate, as exact email
	// addresses or "glob@domain" patterns ("*@pingcap.com"). An empty list
	// allows nobody: the check is fail-closed, so a missing configuration
	// denies rather than opens.
	AllowPrincipals []string
	// ReadPrincipals grants additional workloads read access only.
	ReadPrincipals []string
	// Logger records denied and would-be-denied decisions. Nil disables
	// logging.
	Logger *zerolog.Logger
}

// Decision is the outcome of one check.
type Decision struct {
	Allowed bool
	// Reason explains a denial in one short phrase, safe to put in a log.
	Reason string
	// Enforced is false for mutation allowlist decisions in off or observe mode.
	Enforced bool
}

// Denied reports a decision that should turn into a response.
func (d Decision) Denied() bool {
	return !d.Allowed && d.Enforced
}

// WorkspaceBrowser applies the same verified Workspace boundary as the gateway.
func WorkspaceBrowser(u identity.User) bool {
	return u.Browser && !u.Service && u.Email != "" && strings.EqualFold(u.HostedDomain, "pingcap.com")
}

// Decide answers whether principal may perform action.
//
// Mutation rollout modes never relax read access. HTTP callers must already
// have passed credential verification before invoking this policy.
func (p Policy) Decide(principal identity.User, hasPrincipal bool, action Action) Decision {
	if !hasPrincipal || (principal.Email == "" && principal.ID == "") {
		return Decision{Reason: "no authenticated principal", Enforced: true}
	}
	if action == ActionRead {
		if WorkspaceBrowser(principal) || p.workloadCanRead(principal) {
			return Decision{Allowed: true, Enforced: true}
		}
		return Decision{Reason: "principal is not allowed to read", Enforced: true}
	}
	mode, _ := ParseMode(string(p.Mode))
	enforced := mode == ModeEnforce
	if mode == ModeOff {
		// Explicit legacy behaviour: nothing is enforced and nothing is recorded.
		return Decision{Allowed: true}
	}
	if !p.principalAllowed(principal) {
		return Decision{Allowed: false, Reason: "principal is not allowed to mutate", Enforced: enforced}
	}
	return Decision{Allowed: true, Enforced: enforced}
}

func (p Policy) workloadCanRead(u identity.User) bool {
	if !u.Service || u.Email == "" {
		return false
	}
	if p.principalAllowed(u) {
		return true
	}
	for _, reader := range p.ReadPrincipals {
		if strings.EqualFold(strings.TrimSpace(reader), u.Email) {
			return true
		}
	}
	return false
}

// principalAllowed matches the principal against AllowPrincipals.
//
// A pattern without a leading "*" must match the whole address. A pattern with
// a leading "*" matches its suffix, so "*@pingcap.com" accepts every address in
// that domain. Matching is case-insensitive and never falls back to "allow all"
// on an empty list.
func (p Policy) principalAllowed(principal identity.User) bool {
	email := strings.ToLower(strings.TrimSpace(principal.Email))
	if email == "" {
		// A principal without an email cannot be matched by an email pattern,
		// so it is only allowed when the list names its ID exactly.
		email = strings.ToLower(strings.TrimSpace(principal.ID))
	}
	if email == "" {
		return false
	}
	for _, pattern := range p.AllowPrincipals {
		pattern = strings.ToLower(strings.TrimSpace(pattern))
		if pattern == "" {
			continue
		}
		if suffix, ok := strings.CutPrefix(pattern, "*"); ok {
			if strings.HasSuffix(email, suffix) {
				return true
			}
			continue
		}
		if email == pattern {
			return true
		}
	}
	return false
}

// logger returns a usable logger even when none was configured.
func (p Policy) logger() zerolog.Logger {
	if p.Logger == nil {
		return zerolog.Nop()
	}
	return *p.Logger
}

// ActionForMethod classifies an HTTP method.
func ActionForMethod(method string) Action {
	switch method {
	case http.MethodGet, http.MethodHead, http.MethodOptions:
		return ActionRead
	default:
		return ActionMutate
	}
}

// Middleware applies a fixed policy to every request.
//
// It reads the principal set by the service identity middleware. A denied
// request answers 401 for missing identity or 403 for insufficient rights.
func (p Policy) Middleware(next http.Handler) http.Handler {
	return LiveMiddleware(func() Policy { return p }, next)
}

// LiveMiddleware applies a policy that is read on every request.
//
// The service hot-reloads its configuration, and mode and allow_principals are
// exactly the values an operator changes while watching the log. Reading them
// per request makes such a change take effect without a restart; a captured
// policy would keep enforcing the old list until the pod happened to roll.
func LiveMiddleware(policy func() Policy, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := policy()
		if mode, err := ParseMode(string(p.Mode)); err != nil {
			// An unset mode is as dangerous as a typo: both used to mean
			// "allow every mutation". Say so loudly, then fail closed.
			logger := p.logger()
			logger.Warn().
				Str("mode", string(p.Mode)).
				Err(err).
				Msg("authorization mode is not usable, failing closed")
			p.Mode = mode
		}
		principal, has := identity.FromContext(r.Context())
		action := ActionForMethod(r.Method)
		decision := p.Decide(principal, has, action)
		if !decision.Allowed {
			logger := p.logger().With().
				Str("method", r.Method).
				Str("path", r.URL.Path).
				Str("action", string(action)).
				Str("reason", decision.Reason).
				Str("mode", string(p.Mode)).
				Str("principal", principal.Email).
				Bool("service", principal.Service).
				Bool("enforced", decision.Enforced).
				Logger()
			if decision.Enforced {
				logger.Warn().Msg("authorization denied")
				status := http.StatusForbidden
				if !has || (principal.Email == "" && principal.ID == "") {
					status = http.StatusUnauthorized
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				_, _ = w.Write([]byte(`{"name":"unauthorized","message":"` + decision.Reason + `"}`))
				return
			}
			logger.Info().Msg("authorization would deny (observe mode)")
		}
		next.ServeHTTP(w, r)
	})
}
