// Package web serves the HTML forms and the opt-in Portal API behind the same OIDC boundary.
package web

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"embed"
	"encoding/base64"
	"errors"
	"fmt"
	"html/template"
	"log"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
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

//go:embed templates/*.html
var templateFS embed.FS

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
	tmpl             *template.Template
	mux              *http.ServeMux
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
		tmpl:             template.Must(template.ParseFS(templateFS, "templates/*.html")),
	}
	h.mux = http.NewServeMux()
	h.mux.HandleFunc("GET /{$}", h.form)
	h.mux.HandleFunc("POST /requests", h.create)
	h.mux.HandleFunc("GET /requests", h.list)
	h.mux.HandleFunc("GET /pending", h.pending)
	h.mux.HandleFunc("GET /requests/{id}", h.detail)
	h.mux.HandleFunc("POST /requests/{id}/approve", h.approve)
	h.mux.HandleFunc("POST /requests/{id}/reject", h.reject)
	h.mux.HandleFunc("POST /requests/{id}/revoke", h.revoke)
	return h
}

func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	secureHeaders(w)
	api := strings.HasPrefix(r.URL.Path, "/api/v1/")
	if api && !h.config.Current().PortalAPI {
		http.NotFound(w, r)
		return
	}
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
	cfg := h.config.Current()
	if r.Method == http.MethodGet || r.Method == http.MethodHead {
		if cfg.PortalAPI && r.URL.Path == "/login" {
			http.Redirect(w, r, "/web/delivery/requests", http.StatusFound)
			return
		}
		if cfg.PortalRedirect {
			redirectLegacy(w, r)
			return
		}
	}
	h.mux.ServeHTTP(w, r)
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

type pageData struct {
	// Base is the browser-facing path prefix these pages are mounted under
	// (for example /dl/grants). The gateway strips it before the request
	// arrives, so every link and redirect has to add it back.
	Base     string
	Identity *auth.Identity
	CSRF     string
	Error    string
	Notice   string
	Form     formValues

	TTL        string
	TTLCustom  string
	TTLOptions []ttlOption
	MaxTTL     string
	Request    *store.Request
	Files      []*store.Request
	Pending    []*store.Request
	Approver   bool
	CanApprove bool
	CanRevoke  bool
}

type formValues struct {
	// Targets is the raw one-target-per-line block, kept verbatim so a rejected
	// submission can be corrected instead of retyped.
	Targets string
	// TTL is the selected preset; TTLCustom overrides it when filled.
	TTL       string
	TTLCustom string
	Note      string
}

// ttlOption is one entry of the TTL dropdown. Presets keep the common lifetimes
// one click away while the free-text field stays available for odd values.
type ttlOption struct {
	Value    string
	Label    string
	Selected bool
}

var ttlPresets = []struct{ value, label string }{
	{"30m", "30 minutes"},
	{"1h", "1 hour"},
	{"2h", "2 hours"},
	{"4h", "4 hours"},
	{"8h", "8 hours"},
	{"24h", "24 hours (default)"},
	{"72h", "72 hours"},
	{"168h", "168 hours (max)"},
}

// ttlOptions lists the presets that fit under the configured maximum and marks
// the configured default. When the default is not a preset, it is added so the
// form never silently falls back to a different lifetime.
func ttlOptions(defaultSeconds, maxSeconds int64) []ttlOption {
	out := make([]ttlOption, 0, len(ttlPresets)+1)
	selected := false
	for _, preset := range ttlPresets {
		seconds, err := parseTTL(preset.value)
		if err != nil || seconds > maxSeconds {
			continue
		}
		option := ttlOption{Value: preset.value, Label: preset.label}
		if seconds == defaultSeconds {
			option.Selected = true
			selected = true
		}
		out = append(out, option)
	}
	if !selected && defaultSeconds > 0 && defaultSeconds <= maxSeconds {
		value := (time.Duration(defaultSeconds) * time.Second).String()
		out = append([]ttlOption{{Value: value, Label: "default (" + value + ")", Selected: true}}, out...)
	}
	return out
}

func (h *handler) form(w http.ResponseWriter, r *http.Request) {
	cfg := h.config.Current()
	identity, _ := auth.IdentityFrom(r.Context())
	values := formValuesFromQuery(r)
	if values.TTL == "" {
		for _, option := range ttlOptions(cfg.DefaultTTLSeconds, cfg.MaxTTLSeconds) {
			if option.Selected {
				values.TTL = option.Value
				break
			}
		}
	}
	h.render(w, "form.html", pageData{
		Identity:   identity,
		CSRF:       formToken(csrfToken(w, r), identity),
		Form:       values,
		TTLOptions: ttlOptions(cfg.DefaultTTLSeconds, cfg.MaxTTLSeconds),
		MaxTTL:     (time.Duration(cfg.MaxTTLSeconds) * time.Second).String(),
		Approver:   h.config.IsApprover(identity.Email),
	})
}

// formValuesFromQuery prefills the form from the URL so a legacy
// /dl/oci-file/<repo>?file=&tag= link can be turned into an approval request by
// editing the host and prefix. The repository and tag are shared by every
// prefilled target; unknown or malformed values are ignored, and the query never
// influences authorization.
func formValuesFromQuery(r *http.Request) formValues {
	q := r.URL.Query()
	// TTL is deliberately not taken from the query: it is a decision the
	// requester makes in the form, and defaulting it keeps the URL harmless.
	repo := clip(strings.TrimSpace(q.Get("repository")), 512)
	tag := clip(strings.TrimSpace(q.Get("tag")), 128)
	values := formValues{Note: clip(strings.TrimSpace(q.Get("note")), maxNote)}
	seen := map[string]bool{}
	var lines []string
	add := func(raw string) {
		for _, name := range splitFiles(strings.ReplaceAll(raw, ",", "\n")) {
			if seen[name] {
				continue
			}
			seen[name] = true
			lines = append(lines, strings.Join(nonEmpty(repo, tag, name), " "))
		}
	}
	for _, raw := range q["file"] {
		add(raw)
	}
	add(q.Get("files"))
	values.Targets = strings.Join(lines, "\n")
	return values
}

func nonEmpty(values ...string) []string {
	out := make([]string, 0, len(values))
	for _, v := range values {
		if v != "" {
			out = append(out, v)
		}
	}
	return out
}

func clip(value string, limit int) string {
	if limit > 0 && utf8.RuneCountInString(value) > limit {
		return string([]rune(value)[:limit])
	}
	return value
}

func (h *handler) create(w http.ResponseWriter, r *http.Request) {
	identity, _ := auth.IdentityFrom(r.Context())
	r.Body = http.MaxBytesReader(w, r.Body, maxBody)
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	if !validCSRF(r, identity) {
		h.deny()
		http.Error(w, "Form expired or account changed. Reload the page and review before submitting.", http.StatusForbidden)
		return
	}
	values, ttl, targets, err := h.parseForm(r)
	if err != nil {
		cfg := h.config.Current()
		h.render(w, "form.html", pageData{
			Identity:   identity,
			CSRF:       formToken(csrfToken(w, r), identity),
			Error:      err.Error(),
			Form:       values,
			TTLOptions: ttlOptions(cfg.DefaultTTLSeconds, cfg.MaxTTLSeconds),
			MaxTTL:     (time.Duration(cfg.MaxTTLSeconds) * time.Second).String(),
			Approver:   h.config.IsApprover(identity.Email),
		})
		return
	}

	h.finishForm(w, r, h.submit(r.Context(), identity, values.Note, ttl, targets, ""))
}

func (h *handler) list(w http.ResponseWriter, r *http.Request) {
	identity, _ := auth.IdentityFrom(r.Context())
	files, err := h.store.ListByRequester(r.Context(), identity.Email, 100)
	if err != nil {
		http.Error(w, "unavailable", http.StatusServiceUnavailable)
		return
	}
	data := pageData{Identity: identity, Files: files, Approver: h.config.IsApprover(identity.Email)}
	if data.Approver {
		pending, err := h.store.ListPending(r.Context(), 100)
		if err != nil {
			http.Error(w, "unavailable", http.StatusServiceUnavailable)
			return
		}
		data.Pending = pending
	}
	h.render(w, "list.html", data)
}

func (h *handler) detail(w http.ResponseWriter, r *http.Request) {
	identity, _ := auth.IdentityFrom(r.Context())
	req, err := h.store.GetRequest(r.Context(), r.PathValue("id"))
	if errors.Is(err, store.ErrNotFound) {
		http.NotFound(w, r)
		return
	}
	if err != nil {
		http.Error(w, "unavailable", http.StatusServiceUnavailable)
		return
	}
	if req.RequesterEmail != identity.Email && !h.config.IsApprover(identity.Email) {
		http.NotFound(w, r)
		return
	}
	notice := ""
	switch r.URL.Query().Get("notice") {
	case "already-decided":
		notice = "This request was already handled; the page shows its current state."
	case "not-revocable":
		notice = "This request can no longer be revoked."
	}
	approver := h.config.IsApprover(identity.Email)
	h.render(w, "detail.html", pageData{
		Identity:   identity,
		CSRF:       formToken(csrfToken(w, r), identity),
		TTL:        (time.Duration(req.TTLSeconds) * time.Second).String(),
		Notice:     notice,
		Request:    req,
		Approver:   approver,
		CanApprove: approver && req.Status == store.StatusPending && req.RequesterEmail != identity.Email,
		CanRevoke: (req.RequesterEmail == identity.Email || approver) &&
			(req.Status == store.StatusPending || req.Status == store.StatusApproved),
	})
}

func (h *handler) pending(w http.ResponseWriter, r *http.Request) {
	identity, _ := auth.IdentityFrom(r.Context())
	if !h.config.IsApprover(identity.Email) {
		h.deny()
		http.Error(w, "forbidden", http.StatusForbidden)
		return
	}
	pending, err := h.store.ListPending(r.Context(), 100)
	if err != nil {
		http.Error(w, "unavailable", http.StatusServiceUnavailable)
		return
	}
	h.render(w, "pending.html", pageData{Identity: identity, Pending: pending, Approver: true})
}

func (h *handler) approve(w http.ResponseWriter, r *http.Request) {
	h.decide(w, r, store.StatusApproved)
}

func (h *handler) reject(w http.ResponseWriter, r *http.Request) {
	h.decide(w, r, store.StatusRejected)
}

func (h *handler) decide(w http.ResponseWriter, r *http.Request, to store.Status) {
	identity, _ := auth.IdentityFrom(r.Context())
	r.Body = http.MaxBytesReader(w, r.Body, maxBody)
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	if !validCSRF(r, identity) {
		h.deny()
		http.Error(w, "Form expired or account changed. Reload the page and review before submitting.", http.StatusForbidden)
		return
	}
	h.finishForm(w, r, h.applyDecision(r.Context(), identity, r.PathValue("id"), to, strings.TrimSpace(r.PostFormValue("note"))))
}

func (h *handler) revoke(w http.ResponseWriter, r *http.Request) {
	identity, _ := auth.IdentityFrom(r.Context())
	r.Body = http.MaxBytesReader(w, r.Body, maxBody)
	if err := r.ParseForm(); err != nil {
		http.Error(w, "invalid form", http.StatusBadRequest)
		return
	}
	if !validCSRF(r, identity) {
		h.deny()
		http.Error(w, "Form expired or account changed. Reload the page and review before submitting.", http.StatusForbidden)
		return
	}
	h.finishForm(w, r, h.withdraw(r.Context(), identity, r.PathValue("id"), store.Status(r.PostFormValue("expectedStatus"))))
}

// updateCards patches the cards that announced the request. It runs in the
// background: a stale card must never block or fail the decision.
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

func (h *handler) render(w http.ResponseWriter, name string, data pageData) {
	data.Base = h.basePath()
	if err := h.tmpl.ExecuteTemplate(w, name, data); err != nil {
		h.logger.Printf("render %s failed", name)
		http.Error(w, "unavailable", http.StatusInternalServerError)
	}
}

// basePath is the path the approval pages are published under, taken from
// public_url. The HTTP route rewrites that prefix to / before forwarding, so
// responses must rebuild it; otherwise links and redirects escape to the
// parent host, where another application answers them.
func (h *handler) basePath() string {
	if h.config == nil {
		return ""
	}
	u, err := url.Parse(h.config.Current().PublicURL)
	if err != nil {
		return ""
	}
	base := strings.TrimSuffix(u.Path, "/")
	if base == "/" {
		return ""
	}
	return base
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

// The browser can switch Google accounts in another tab while an HTML form
// remains open. Bind the hidden value to its original actor. The JSON API has
// its own account check and continues to use the original double-submit token.
func formToken(cookie string, actor *auth.Identity) string {
	if actor == nil || actor.Email == "" || !validToken(cookie) {
		return ""
	}
	mac := hmac.New(sha256.New, []byte(cookie))
	fmt.Fprintf(mac, "approval-form-v1:%d:%s%s", len(actor.Subject), actor.Subject, actor.Email)
	return base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

func validCSRF(r *http.Request, actor *auth.Identity) bool {
	cookies := r.CookiesNamed(csrfCookie)
	if len(cookies) != 1 || len(r.PostForm["csrf"]) != 1 {
		return false
	}
	expected := formToken(cookies[0].Value, actor)
	return expected != "" && subtle.ConstantTimeCompare([]byte(expected), []byte(r.PostFormValue("csrf"))) == 1
}

func validToken(token string) bool {
	raw, err := base64.RawURLEncoding.Strict().DecodeString(token)
	return err == nil && len(raw) == 32
}

func (h *handler) parseForm(r *http.Request) (formValues, int64, []store.File, error) {
	cfg := h.config.Current()
	values := formValues{
		Targets:   strings.TrimSpace(r.PostFormValue("targets")),
		TTL:       strings.TrimSpace(r.PostFormValue("ttl")),
		TTLCustom: strings.TrimSpace(r.PostFormValue("ttl_custom")),
		Note:      strings.TrimSpace(r.PostFormValue("note")),
	}
	if values.Targets == "" {
		return values, 0, nil, errors.New("at least one target is required")
	}
	targets, err := parseTargets(values.Targets)
	if err != nil {
		return values, 0, nil, err
	}
	if utf8.RuneCountInString(values.Note) > maxNote {
		return values, 0, nil, errors.New("note is too long")
	}
	rawTTL := values.TTLCustom
	if rawTTL == "" {
		rawTTL = values.TTL
	}
	ttl := cfg.DefaultTTLSeconds
	if rawTTL != "" {
		parsed, err := parseTTL(rawTTL)
		if err != nil {
			return values, 0, nil, errors.New("invalid TTL, use seconds or 2h30m/90s")
		}
		ttl = parsed
	}
	if ttl < 1 || ttl > cfg.MaxTTLSeconds {
		return values, 0, nil, fmt.Errorf("TTL must be between 1 and %d seconds", cfg.MaxTTLSeconds)
	}
	return values, ttl, targets, nil
}

// parseTargets reads the one-target-per-line block into the files to request.
// Each line is "<repository> <tag> <filename>" separated by whitespace, so one
// request may span several repositories. Blank lines are skipped, and an
// identical repository/tag/filename is only kept once: the store's unique index
// is per request, and approving the same file twice would issue two shares.
func parseTargets(raw string) ([]store.File, error) {
	seen := map[string]bool{}
	targets := make([]store.File, 0, maxTargets)
	for i, line := range strings.Split(raw, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) != 3 {
			return nil, fmt.Errorf("line %d: use <repository> <tag> <filename>", i+1)
		}
		repo, tag, name := fields[0], fields[1], fields[2]
		if !validRepository(repo) {
			return nil, fmt.Errorf("line %d: invalid repository", i+1)
		}
		if !tagPattern.MatchString(tag) {
			return nil, fmt.Errorf("line %d: invalid tag", i+1)
		}
		if !validFilename(name) {
			return nil, fmt.Errorf("line %d: invalid filename %q", i+1, name)
		}
		key := repo + "\x00" + tag + "\x00" + name
		if seen[key] {
			continue
		}
		seen[key] = true
		targets = append(targets, store.File{Repository: repo, Tag: tag, Filename: name})
	}
	if len(targets) == 0 {
		return nil, errors.New("at least one target is required")
	}
	if len(targets) > maxTargets {
		return nil, fmt.Errorf("provide 1-%d targets", maxTargets)
	}
	return targets, nil
}

// parseTTL accepts a plain number of seconds (86400) or a Go duration such as
// 24h, 1m, 30s or 2h30m. Day and week units are rejected so each TTL has one
// spelling. Only the bare-seconds fallback is ours; the rest is time.
func parseTTL(raw string) (int64, error) {
	s := strings.TrimSpace(strings.ToLower(raw))
	if s == "" {
		return 0, errors.New("empty TTL")
	}
	if v, err := strconv.ParseInt(s, 10, 64); err == nil {
		return v, nil
	}
	d, err := time.ParseDuration(s)
	if err != nil {
		return 0, errors.New("invalid TTL")
	}
	return int64(d / time.Second), nil
}

func splitFiles(raw string) []string {
	seen := map[string]bool{}
	var out []string
	for _, line := range strings.Split(raw, "\n") {
		name := strings.TrimSpace(line)
		if name == "" || seen[name] {
			continue
		}
		seen[name] = true
		out = append(out, name)
	}
	return out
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
