// Package web serves the OIDC-protected Delivery Approval API.
package web

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"log"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/approval"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/metrics"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

const (
	csrfCookie = "approval_csrf"
	// maxTargets bounds one request. A release set of one product needs roughly
	// 10-30 files, and the approval card has to stay readable.
	maxTargets = 30
	maxBody    = 64 * 1024
	maxNote    = 1024
)

var (
	tagPattern  = regexp.MustCompile(`^[\w][\w.-]{0,127}$`)
	repoPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]+)?(?:/[A-Za-z0-9._-]+)+$`)
)

var now = func() time.Time { return time.Now().UTC() }

type Deliverer interface {
	Deliver(ctx context.Context, requestID string) error
}

type ApprovalNotifier interface {
	NotifyApproval(ctx context.Context, req *store.Request) ([]store.ApprovalCard, error)
}

// CardUpdater patches the approval cards that were already delivered, so an
// approver does not open a card whose buttons no longer apply. Implementations
// are best effort: a stale or recalled card must never fail a decision.
type CardUpdater interface {
	UpdateApprovalCards(ctx context.Context, req *store.Request, cards []store.ApprovalCard, outcome, actor, note string) error
}

type DecisionNotifier interface {
	NotifyDecision(ctx context.Context, req *store.Request, decision, note string) error
}

type Options struct {
	Store            store.Store
	Config           *config.Manager
	Auth             auth.Validator
	Revoker          approval.Revoker
	Delivery         Deliverer
	ApprovalNotifier ApprovalNotifier
	DecisionNotifier DecisionNotifier
	Cards            CardUpdater
	Metrics          *metrics.Metrics
	Logger           *log.Logger
}

type handler struct {
	store            store.Store
	config           *config.Manager
	auth             auth.Validator
	metrics          *metrics.Metrics
	revoker          approval.Revoker
	delivery         Deliverer
	approvalNotifier ApprovalNotifier
	decisionNotifier DecisionNotifier
	cards            CardUpdater
	logger           *log.Logger
}

func New(opts Options) http.Handler {
	logger := opts.Logger
	if logger == nil {
		logger = log.Default()
	}
	h := &handler{
		store:            opts.Store,
		config:           opts.Config,
		auth:             opts.Auth,
		metrics:          opts.Metrics,
		revoker:          opts.Revoker,
		delivery:         opts.Delivery,
		approvalNotifier: opts.ApprovalNotifier,
		decisionNotifier: opts.DecisionNotifier,
		cards:            opts.Cards,
		logger:           logger,
	}
	return h
}

func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	secureHeaders(w)
	api := strings.HasPrefix(r.URL.Path, "/api/v1/")
	identity, err := h.authenticate(r)
	if err != nil {
		if api {
			h.deny()
			status := http.StatusUnauthorized
			if errors.Is(err, auth.ErrForbidden) {
				status = http.StatusForbidden
			}
			h.apiError(w, status)
			return
		}
		if errors.Is(err, auth.ErrForbidden) {
			h.deny()
			http.Error(w, "forbidden", http.StatusForbidden)
			return
		}
		h.deny()
		http.Error(w, "unauthorized", http.StatusUnauthorized)
		return
	}
	r = r.WithContext(auth.WithIdentity(r.Context(), identity))
	if api {
		h.serveAPI(w, r, identity)
		return
	}
	// The independent login flow still needs a fixed landing page.
	if (r.Method == http.MethodGet || r.Method == http.MethodHead) && r.URL.Path == "/login" {
		http.Redirect(w, r, "/web/delivery/requests", http.StatusFound)
		return
	}
	if r.Method == http.MethodPost && retiredForm(r.URL.Path) {
		http.Error(w, "This form is retired. Check /web/delivery/requests before submitting a new request.", http.StatusGone)
		return
	}
	http.NotFound(w, r)
}

func retiredForm(path string) bool {
	if path == "/requests" {
		return true
	}
	rest, ok := strings.CutPrefix(path, "/requests/")
	id, action, found := strings.Cut(rest, "/")
	return ok && found && id != "" && (action == "approve" || action == "reject" || action == "revoke")
}

func (h *handler) authenticate(r *http.Request) (*auth.Identity, error) {
	values := r.Header.Values("X-Approval-Id-Token")
	if len(values) != 1 {
		return nil, auth.ErrUnauthenticated
	}
	token := strings.TrimSpace(values[0])
	if token == "" || len(token) > 8192 {
		return nil, auth.ErrUnauthenticated
	}
	return h.auth.Validate(r.Context(), token)
}

func (h *handler) updateCards(req *store.Request, outcome, actor, note string) {
	if h.cards == nil {
		return
	}
	snapshot := *req
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		cards, err := h.store.ListApprovalCards(ctx, snapshot.ID)
		if err != nil {
			h.logger.Printf("approval cards lookup failed request=%s", snapshot.ID)
			return
		}
		if len(cards) == 0 {
			return
		}
		if err := h.cards.UpdateApprovalCards(ctx, &snapshot, cards, outcome, actor, note); err != nil {
			h.logger.Printf("approval card update failed request=%s", snapshot.ID)
		}
	}()
}

func (h *handler) deny() {
	if h.metrics != nil {
		h.metrics.Denied.Add(1)
	}
}

func secureHeaders(w http.ResponseWriter) {
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("X-Frame-Options", "DENY")
	w.Header().Set("Content-Security-Policy", "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
}

func csrfToken(w http.ResponseWriter, r *http.Request) string {
	if c, err := r.Cookie(csrfCookie); err == nil && validToken(c.Value) {
		return c.Value
	}
	var raw [32]byte
	if _, err := rand.Read(raw[:]); err != nil {
		return ""
	}
	token := base64.RawURLEncoding.EncodeToString(raw[:])
	http.SetCookie(w, &http.Cookie{
		Name:     csrfCookie,
		Value:    token,
		Path:     "/",
		HttpOnly: true,
		Secure:   true,
		SameSite: http.SameSiteLaxMode,
	})
	return token
}

func validToken(token string) bool {
	raw, err := base64.RawURLEncoding.Strict().DecodeString(token)
	return err == nil && len(raw) == 32
}

func validRepository(repo string) bool {
	return len(repo) <= 512 && repoPattern.MatchString(repo) && !strings.Contains(repo, "..")
}

func validFilename(name string) bool {
	if name == "" || len(name) > 255 || !utf8.ValidString(name) || name == "." || name == ".." || strings.ContainsAny(name, "/\\") {
		return false
	}
	return !strings.ContainsFunc(name, unicode.IsControl)
}
