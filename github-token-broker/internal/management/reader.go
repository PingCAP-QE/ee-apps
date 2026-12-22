// Package management projects a broker snapshot. It has no issuer, GitHub
// installation client, TokenReview client, credential cache or GSA exchanger.
package management

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"path"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/config"
)

type Request struct {
	Caller       authz.Caller      `json:"caller"`
	Repo         string            `json:"repo"`
	Repositories []string          `json:"repositories"`
	Permissions  map[string]string `json:"permissions"`
	Digest       string            `json:"digest"`
}
type Grant struct {
	Rule   int          `json:"rule"`
	Entry  int          `json:"entry"`
	Caller authz.Caller `json:"caller"`
	authz.Allow
}
type Decision struct {
	Digest       string            `json:"digest"`
	Allowed      bool              `json:"allowed"`
	GSACandidate bool              `json:"gsaCandidate"`
	Reason       string            `json:"reason"`
	Match        *Grant            `json:"match,omitempty"`
	Permissions  map[string]string `json:"permissions"`
}
type Report struct {
	config.Snapshot
	Instance   string    `json:"instance"`
	ObservedAt time.Time `json:"observedAt"`
	Target     string    `json:"target"`
}

var name = regexp.MustCompile(`^[a-zA-Z0-9_.-]{1,253}$`)
var invalid = errors.New("invalid simulation")

func simulate(s config.Snapshot, r Request) (Decision, error) {
	var d Decision
	owner, repo, _ := strings.Cut(r.Repo, "/")
	for _, n := range []string{owner, repo, r.Caller.Namespace, r.Caller.ServiceAccount} {
		if !name.MatchString(n) || n == "." || n == ".." {
			return d, invalid
		}
	}
	repos := []string{repo}
	seen := map[string]bool{}
	for _, n := range r.Repositories {
		if !name.MatchString(n) || n == "." || n == ".." {
			return d, invalid
		}
		k := strings.ToLower(n)
		if !seen[k] && !strings.EqualFold(n, repo) {
			repos = append(repos, n)
		}
		seen[k] = true
	}
	if len(r.Repositories) > 0 && !seen[strings.ToLower(repo)] {
		return d, invalid
	}
	d.Permissions = authz.NormalizePermissions(r.Permissions)
	if len(r.Permissions) > 0 && len(r.Permissions) != len(d.Permissions) {
		return d, invalid
	}
	for k, v := range d.Permissions {
		if !name.MatchString(k) || (v != "read" && v != "write") {
			return d, invalid
		}
	}
	d.Digest = s.Digest
	d.GSACandidate = s.Config.GSA.CanDelegate(owner, repo, repos, d.Permissions)
	policy := s.Config.EffectivePolicy()
	_, err := policy.Authorize(r.Caller, owner, repo, repos, d.Permissions)
	switch {
	case errors.Is(err, authz.ErrCallerNotAllowed):
		d.Reason = "caller_or_owner"
	case errors.Is(err, authz.ErrPermissionNotAllowed):
		d.Reason = "permission"
	case errors.Is(err, authz.ErrRepositoryNotAllowed):
		d.Reason = "repository"
	case err != nil:
		return Decision{}, invalid
	default:
		d.Allowed = true
		d.Reason = "matched"
		// Locate the first winning entry using the same evaluator, never union grants.
		for i, rule := range policy.Rules {
			if rule.Caller != r.Caller {
				continue
			}
			for j, g := range rule.Allow {
				single := authz.Policy{Rules: []authz.Rule{{Caller: rule.Caller, Allow: []authz.Allow{g}}}}
				if _, e := single.Authorize(r.Caller, owner, repo, repos, d.Permissions); e == nil {
					d.Match = &Grant{i + 1, j + 1, rule.Caller, g}
					return d, nil
				}
			}
		}
		return Decision{}, invalid
	}
	return d, nil
}

type Page struct {
	Digest  string  `json:"digest"`
	Entries []Grant `json:"entries"`
	Total   int     `json:"total"`
}

func policies(s config.Snapshot, q url.Values) (Page, error) {
	p := Page{Digest: s.Digest, Entries: []Grant{}}
	limit, page := 25, 1
	for k, v := range q {
		if len(v) != 1 || len(v[0]) > 512 {
			return p, invalid
		}
		switch k {
		case "limit":
			limit, _ = strconv.Atoi(v[0])
		case "page":
			page, _ = strconv.Atoi(v[0])
		case "caller", "repo":
		default:
			return p, invalid
		}
	}
	if limit < 1 || limit > 100 || page < 1 || page > 100000 {
		return p, invalid
	}
	caller, target := q.Get("caller"), strings.ToLower(q.Get("repo"))
	owner, repo, _ := strings.Cut(target, "/")
	if target != "" && (!name.MatchString(owner) || !name.MatchString(repo)) {
		return p, invalid
	}
	for i, rule := range s.Config.EffectivePolicy().Rules {
		if caller != "" && !strings.Contains(rule.Caller.Namespace+"/"+rule.Caller.ServiceAccount, caller) {
			continue
		}
		for j, a := range rule.Allow {
			if target != "" {
				if a.Owner != "*" && !strings.EqualFold(a.Owner, owner) {
					continue
				}
				match := false
				for _, pattern := range a.Repositories {
					if ok, _ := path.Match(strings.ToLower(pattern), repo); ok {
						match = true
						break
					}
				}
				if !match {
					continue
				}
			}
			if p.Total >= (page-1)*limit && len(p.Entries) < limit {
				p.Entries = append(p.Entries, Grant{i + 1, j + 1, rule.Caller, a})
			}
			p.Total++
		}
	}
	return p, nil
}

func Reader(s *config.Store, instance, proof string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if proof == "" || len(r.Header.Values("Authorization")) != 1 || subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+proof)) != 1 {
			w.WriteHeader(401)
			return
		}
		snap := s.Snapshot()
		var data any
		switch r.URL.EscapedPath() {
		case "/status":
			if r.Method != "GET" {
				w.WriteHeader(405)
				return
			}
			data = Report{snap, instance, time.Now().UTC(), s.ProjectedDigest()}
		case "/policies":
			if r.Method != "GET" {
				w.WriteHeader(405)
				return
			}
			q, err := url.ParseQuery(r.URL.RawQuery)
			if err != nil {
				w.WriteHeader(400)
				return
			}
			p, err := policies(snap, q)
			if err != nil {
				w.WriteHeader(400)
				return
			}
			data = p
		case "/simulations":
			if r.Method != "POST" {
				w.WriteHeader(405)
				return
			}
			var input Request
			dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 16384))
			dec.DisallowUnknownFields()
			if dec.Decode(&input) != nil || dec.Decode(&struct{}{}) != io.EOF {
				w.WriteHeader(400)
				return
			}
			if input.Digest != "" && input.Digest != snap.Digest {
				w.WriteHeader(409)
				return
			}
			d, err := simulate(snap, input)
			if err != nil {
				w.WriteHeader(400)
				return
			}
			data = d
		default:
			w.WriteHeader(404)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(data)
	})
}
