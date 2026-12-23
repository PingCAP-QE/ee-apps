package web

import (
	"encoding/base64"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/auth"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

const requestPageSize = 100

var requestCursorID = regexp.MustCompile(`^[a-zA-Z0-9-]{1,36}$`)

func readRequestCursor(value string) *store.RequestCursor {
	if len(value) > 100 {
		return nil
	}
	decoded, err := base64.RawURLEncoding.DecodeString(value)
	if err != nil {
		return nil
	}
	stamp, id, ok := strings.Cut(string(decoded), "/")
	if !ok || !requestCursorID.MatchString(id) {
		return nil
	}
	createdAt, err := time.Parse(time.RFC3339Nano, stamp)
	if err != nil || createdAt.IsZero() || createdAt.Year() < 1000 {
		return nil
	}
	return &store.RequestCursor{CreatedAt: createdAt.UTC(), ID: id}
}

func (h *handler) readRequestList(w http.ResponseWriter, r *http.Request, actor *auth.Identity, approver, pending bool) {
	if pending && !approver {
		h.apiError(w, http.StatusForbidden)
		return
	}
	query, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil || len(query["cursor"]) > 1 {
		h.apiError(w, http.StatusBadRequest)
		return
	}
	list := store.RequestList{Email: actor.Email, Limit: requestPageSize + 1}
	if query.Has("cursor") {
		list.After = readRequestCursor(query.Get("cursor"))
		if list.After == nil {
			h.apiError(w, http.StatusBadRequest)
			return
		}
	}
	if pending {
		list.PendingAt = now()
		list.Subject = actor.Subject
	}
	rows, err := h.store.ListRequests(r.Context(), list)
	if err != nil {
		h.apiError(w, http.StatusServiceUnavailable)
		return
	}
	hasMore := len(rows) > requestPageSize
	if hasMore {
		rows = rows[:requestPageSize]
	}
	data := make([]map[string]any, 0, len(rows))
	var last *store.Request
	for _, req := range rows {
		if pending {
			if !req.IsPending() || !req.ExpiresAt.After(list.PendingAt) || owns(req, actor) {
				continue
			}
		} else if req.RequesterEmail != actor.Email {
			continue
		}
		data = append(data, view(req, actor, approver))
		last = req
	}
	if hasMore && last != nil {
		cursor := last.CreatedAt.UTC().Format(time.RFC3339Nano) + "/" + last.ID
		w.Header().Set("X-Next-Cursor", base64.RawURLEncoding.EncodeToString([]byte(cursor)))
	}
	sendJSON(w, http.StatusOK, data)
}
