package web

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
	"github.com/google/uuid"
)

type target struct {
	Repository string `json:"repository"`
	Tag        string `json:"tag"`
	Filename   string `json:"filename"`
}

type submission struct {
	Files      []target `json:"files"`
	Purpose    string   `json:"purpose"`
	Note       string   `json:"note"`
	TTLSeconds int64    `json:"ttlSeconds"`
}

type change struct {
	Note           string       `json:"note"`
	ExpectedStatus store.Status `json:"expectedStatus"`
}

func sendJSON(w http.ResponseWriter, status int, data any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(data)
}
func (h *handler) apiError(w http.ResponseWriter, status int) {
	id := uuid.NewString()
	w.Header().Set("X-Request-ID", id)
	h.logger.Printf("approval api error request_id=%s status=%d", id, status)
	sendJSON(w, status, map[string]string{"code": http.StatusText(status), "message": http.StatusText(status), "requestId": id})
}

func (h *handler) serveAPI(w http.ResponseWriter, r *http.Request, actor *auth.Identity) {
	path := strings.TrimPrefix(r.URL.Path, "/api/v1/")
	if path != "me" && (len(r.Header.Values("X-Approval-Account")) != 1 || r.Header.Get("X-Approval-Account") != actor.Email) {
		w.Header().Set("X-Approval-Account-Changed", "true")
		h.apiError(w, 403)
		return
	}
	switch r.Method {
	case http.MethodGet:
		h.readAPI(w, r, actor, path)
	case http.MethodPost:
		if status := h.checkWrite(r); status != 0 {
			h.deny()
			h.apiError(w, status)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, maxBody)
		res := h.writeAPI(r, actor, path)
		if res.status >= 400 {
			h.apiError(w, res.status)
			return
		}
		sendJSON(w, res.status, map[string]string{"id": res.id})
	default:
		h.apiError(w, 405)
	}
}

func (h *handler) checkWrite(r *http.Request) int {
	u, err := url.Parse(h.config.Current().PublicURL)
	if err != nil || len(r.Header.Values("Origin")) != 1 || r.Header.Get("Origin") != u.Scheme+"://"+u.Host {
		return 403
	}
	cookies := r.CookiesNamed(csrfCookie)
	if len(cookies) != 1 || len(r.Header.Values("X-CSRF-Token")) != 1 || !validToken(cookies[0].Value) || subtle.ConstantTimeCompare([]byte(cookies[0].Value), []byte(r.Header.Get("X-CSRF-Token"))) != 1 {
		return 403
	}
	media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if len(r.Header.Values("Content-Type")) != 1 || err != nil || media != "application/json" {
		return 415
	}
	return 0
}

func owns(req *store.Request, actor *auth.Identity) bool {
	return req.RequesterEmail == actor.Email || req.RequesterSub != "" && req.RequesterSub == actor.Subject
}
func expired(req *store.Request) bool { return !req.ExpiresAt.IsZero() && !req.ExpiresAt.After(now()) }

// Explicit allowlist. Never marshal share IDs, ciphertext, subjects or internal errors.
func view(req *store.Request, actor *auth.Identity, approver bool) map[string]any {
	files := make([]map[string]any, 0, len(req.Files))
	for _, f := range req.Files {
		files = append(files, map[string]any{"repository": f.Repository, "tag": f.Tag, "filename": f.Filename, "digest": f.BlobDigest, "size": f.BlobSize, "deliveredAt": f.DeliveredAt})
	}
	return map[string]any{
		"id": req.ID, "requester": req.RequesterEmail, "purpose": req.Purpose, "note": req.Note, "ttlSeconds": req.TTLSeconds,
		"status": req.Status, "deliveryStatus": req.DeliveryStatus, "createdAt": req.CreatedAt, "expiresAt": req.ExpiresAt,
		"decidedAt": req.DecidedAt, "approver": req.ApproverEmail, "decisionNote": req.DecisionNote, "files": files,
		"canDecide": approver && !owns(req, actor) && req.IsPending() && !expired(req),
		"canRevoke": (req.RequesterEmail == actor.Email || approver) && (req.IsPending() || req.Status == store.StatusApproved),
	}
}
func (h *handler) readAPI(w http.ResponseWriter, r *http.Request, actor *auth.Identity, path string) {
	approver := h.config.IsApprover(actor.Email)
	switch path {
	case "me":
		cfg := h.config.Current()
		sendJSON(w, 200, map[string]any{"email": actor.Email, "approver": approver, "defaultTTLSeconds": cfg.DefaultTTLSeconds, "maxTTLSeconds": cfg.MaxTTLSeconds})
	case "csrf":
		token := csrfToken(w, r)
		if token == "" {
			h.apiError(w, 503)
			return
		}
		sendJSON(w, 200, map[string]string{"token": token})
	case "requests", "pending":
		var rows []*store.Request
		var err error
		if path == "pending" {
			if !approver {
				h.apiError(w, 403)
				return
			}
			rows, err = h.store.ListPending(r.Context(), 100)
		} else {
			rows, err = h.store.ListByRequester(r.Context(), actor.Email, 100)
		}
		if err != nil {
			h.apiError(w, 503)
			return
		}
		data := make([]map[string]any, 0, len(rows))
		for _, req := range rows {
			if path == "requests" && req.RequesterEmail != actor.Email {
				continue
			}
			if path == "pending" && (!req.IsPending() || expired(req) || owns(req, actor)) {
				continue
			}
			data = append(data, view(req, actor, approver))
		}
		sendJSON(w, 200, data)
	default:
		id, ok := strings.CutPrefix(path, "requests/")
		if !ok || id == "" || strings.Contains(id, "/") {
			h.apiError(w, 404)
			return
		}
		req, err := h.store.GetRequest(r.Context(), id)
		if errors.Is(err, store.ErrNotFound) || err == nil && !approver && req.RequesterEmail != actor.Email {
			h.apiError(w, 404)
			return
		}
		if err != nil {
			h.apiError(w, 503)
			return
		}
		detail := view(req, actor, approver)
		detail["cleanupPending"] = req.CleanupPending
		sendJSON(w, 200, detail)
	}
}

func decode[T any](r *http.Request) (*T, bool) {
	d := json.NewDecoder(r.Body)
	d.DisallowUnknownFields()
	var obj *T
	if d.Decode(&obj) != nil || obj == nil || d.Decode(new(any)) != io.EOF {
		return nil, false
	}
	return obj, true
}

var keyPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{16,128}$`)

func (h *handler) writeAPI(r *http.Request, actor *auth.Identity, path string) result {
	bad := result{status: 400}
	if path == "requests" {
		body, ok := decode[submission](r)
		key := r.Header.Get("Idempotency-Key")
		if !ok || actor.Subject == "" || len(r.Header.Values("Idempotency-Key")) != 1 || !keyPattern.MatchString(key) || body.Purpose != "customer-delivery" || body.TTLSeconds < 1 || body.TTLSeconds > h.config.Current().MaxTTLSeconds || utf8.RuneCountInString(body.Note) > maxNote || len(body.Files) > maxTargets {
			return bad
		}
		if len(body.Files) == 0 {
			return bad
		}
		targets := make([]store.File, 0, len(body.Files))
		seen := make(map[target]bool, len(body.Files))
		for _, f := range body.Files {
			if !validRepository(f.Repository) || !tagPattern.MatchString(f.Tag) || !validFilename(f.Filename) || strings.ContainsFunc(f.Filename, unicode.IsSpace) {
				return bad
			}
			if seen[f] {
				continue
			}
			seen[f] = true
			targets = append(targets, store.File{Repository: f.Repository, Tag: f.Tag, Filename: f.Filename})
		}
		// Reuse the immutable request PK and the store's transaction as the
		// cross-replica uniqueness constraint. No plaintext keys are persisted.
		id := uuid.NewHash(sha256.New(), uuid.NameSpaceOID, []byte("delivery-v1\x00"+actor.Subject+"\x00"+key), 8).String()
		return h.submit(r.Context(), actor, strings.TrimSpace(body.Note), body.TTLSeconds, targets, id)
	}
	rest, ok := strings.CutPrefix(path, "requests/")
	id, action, hasAction := strings.Cut(rest, "/")
	if !ok || !hasAction || id == "" {
		return result{status: 404}
	}
	body, ok := decode[change](r)
	if !ok {
		return bad
	}
	switch action {
	case "approve", "reject":
		to := store.StatusApproved
		if action == "reject" {
			to = store.StatusRejected
		}
		if body.ExpectedStatus != "" && body.ExpectedStatus != store.StatusPending {
			return bad
		}
		return h.applyDecision(r.Context(), actor, id, to, strings.TrimSpace(body.Note))
	case "revoke":
		if body.ExpectedStatus != store.StatusPending && body.ExpectedStatus != store.StatusApproved {
			return bad
		}
		return h.withdraw(r.Context(), actor, id, body.ExpectedStatus)
	}
	return result{status: 404}
}

// File order can change when TiDB loads the immutable request.
func (h *handler) existing(ctx context.Context, req *store.Request) (result, bool) {
	old, err := h.store.GetRequest(ctx, req.ID)
	if errors.Is(err, store.ErrNotFound) {
		return result{}, false
	}
	if err != nil {
		return result{status: 503}, true
	}
	conflict := result{status: 409}
	if old.RequesterSub != req.RequesterSub || old.RequesterEmail != req.RequesterEmail || old.Note != req.Note || old.Purpose != req.Purpose || old.TTLSeconds != req.TTLSeconds || len(old.Files) != len(req.Files) {
		return conflict, true
	}
	files := map[target]bool{}
	for _, f := range old.Files {
		files[target{f.Repository, f.Tag, f.Filename}] = true
	}
	for _, f := range req.Files {
		if !files[target{f.Repository, f.Tag, f.Filename}] {
			return conflict, true
		}
	}
	return result{status: 200, id: old.ID}, true
}
