package changes

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"unicode/utf8"
)

const Origin = "https://prow.pingcap.net"

// Authorize must validate the session and check this exact domain and
// operation. No request header or JSON attribute is a trusted identity.
type Authorize func(*http.Request, string, string) (Actor, error)

// Handler is an isolated contract harness. Neither broker registers it.
func Handler(q *Queue, reader Reader, authorize Authorize) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json")
		fail := func(code int) { w.WriteHeader(code); _, _ = io.WriteString(w, `{"error":"request denied"}`) }
		domain, path, ok := strings.Cut(strings.TrimPrefix(r.URL.Path, "/"), "-broker/api/v1/")
		if !ok || !domainOK(domain) || r.URL.EscapedPath() != r.URL.Path {
			fail(404)
			return
		}
		parts := strings.Split(path, "/")
		var op string
		switch {
		case r.Method == "POST" && path == "changes":
			op = "propose"
		case r.Method == "POST" && len(parts) == 3 && parts[0] == "changes" && parts[2] == "review":
			op = "review"
		case r.Method == "GET" && len(parts) == 2 && parts[0] == "changes":
			op = "read"
		case r.Method == "GET" && path == "events":
			op = "audit"
		default:
			fail(404)
			return
		}
		if authorize == nil || r.Method == "POST" && (len(r.Header.Values("Origin")) != 1 || r.Header.Get("Origin") != Origin) {
			fail(403)
			return
		}
		a, err := authorize(r, domain, op)
		if err != nil || !a.valid() {
			fail(403)
			return
		}
		var change Change
		var out any
		code := 200
		if op != "audit" && r.URL.RawQuery != "" {
			fail(400)
			return
		}
		switch op {
		case "propose":
			var p Proposal
			if !decode(r, &p) || len(r.Header.Values("Idempotency-Key")) != 1 {
				fail(400)
				return
			}
			change, err = q.Propose(r.Context(), reader, domain, a, r.Header.Get("Idempotency-Key"), p)
			code = 202
		case "review":
			var d struct {
				Digest   string `json:"digest"`
				Decision string `json:"decision"`
			}
			if !decode(r, &d) || (d.Decision != "approve" && d.Decision != "reject") {
				fail(400)
				return
			}
			change, err = q.Review(domain, a, parts[1], d.Digest, d.Decision == "approve")
		case "read":
			out, err = q.Get(domain, parts[1])
		case "audit":
			id := r.URL.Query().Get("change")
			if r.URL.RawQuery != "" && (id == "" || r.URL.RawQuery != "change="+id) {
				fail(400)
				return
			}
			out, err = q.Events(domain, id)
		}
		switch {
		case errors.Is(err, ErrDenied):
			fail(403)
		case errors.Is(err, ErrConflict):
			fail(409)
		case errors.Is(err, ErrInvalid):
			fail(400)
		case err != nil:
			fail(503)
		default:
			if r.Method == "POST" {
				out = map[string]string{"id": change.ID, "digest": change.Digest}
			}
			w.WriteHeader(code)
			_ = json.NewEncoder(w).Encode(out)
		}
	})
}

// Reject ambiguous keys, including case variants accepted by encoding/json.
func decode(r *http.Request, v any) bool {
	const limit = 32 << 10
	if r.Header.Get("Content-Type") != "application/json" {
		return false
	}
	b, err := io.ReadAll(io.LimitReader(r.Body, limit+1))
	if err != nil || len(b) > limit || !utf8.Valid(b) || !unique(json.NewDecoder(bytes.NewReader(b)), 0) {
		return false
	}
	d := json.NewDecoder(bytes.NewReader(b))
	d.DisallowUnknownFields()
	return d.Decode(v) == nil && d.Decode(new(any)) == io.EOF
}
func unique(d *json.Decoder, depth int) bool {
	t, err := d.Token()
	if err != nil || depth > 8 || t == nil {
		return false
	}
	if t != json.Delim('{') && t != json.Delim('[') {
		return true
	}
	seen := map[string]bool{}
	for d.More() {
		if t == json.Delim('{') {
			k, e := d.Token()
			key, ok := k.(string)
			key = strings.ToLower(key)
			if e != nil || !ok || seen[key] {
				return false
			}
			seen[key] = true
		}
		if !unique(d, depth+1) {
			return false
		}
	}
	_, err = d.Token()
	return err == nil
}
