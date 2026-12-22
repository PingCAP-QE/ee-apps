// Package policychange implements single-grant edits without an issuer client.
package policychange

import (
	"bytes"
	"errors"
	"io"
	"reflect"
	"regexp"
	"slices"
	"strings"

	"github.com/PingCAP-QE/ee-apps/github-token-broker/internal/authz"
	"gopkg.in/yaml.v3"
)

type Grant = authz.Allow
type Edit struct {
	Action string `json:"action"`
	Caller string `json:"caller"`
	Rule   int    `json:"rule,omitempty"`
	Entry  int    `json:"entry,omitempty"`
	Grant  *Grant `json:"grant,omitempty"`
}

var (
	invalid    = errors.New("invalid GitHub grant edit")
	callerName = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)
	literal    = regexp.MustCompile(`^[a-zA-Z0-9_.-]{1,100}$`)
	permission = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)
)

// Apply accepts exact repository names only. The trusted inventory must
// positively identify every destination as an ordinary App repository.
// In particular, absence from a possibly partial GSA catalog is insufficient.
func Apply(raw []byte, edit Edit, ordinary func(owner, repo string) bool) ([]byte, error) {
	var p authz.Policy
	d := yaml.NewDecoder(bytes.NewReader(raw))
	d.KnownFields(true)
	if d.Decode(&p) != nil || d.Decode(new(any)) != io.EOF || p.Validate() != nil {
		return nil, invalid
	}
	ns, sa, _ := strings.Cut(edit.Caller, "/")
	if !callerName.MatchString(ns) || len(ns) > 63 || len(sa) > 253 {
		return nil, invalid
	}
	for _, part := range strings.Split(sa, ".") {
		if !callerName.MatchString(part) || len(part) > 63 {
			return nil, invalid
		}
	}
	caller := authz.Caller{Namespace: ns, ServiceAccount: sa}
	var g Grant
	if edit.Action != "revoke" {
		if edit.Grant == nil || ordinary == nil {
			return nil, invalid
		}
		g = *edit.Grant
		if !literal.MatchString(g.Owner) || g.Owner == "." || g.Owner == ".." || len(g.Repositories) == 0 || len(g.MaxPermissions) == 0 {
			return nil, invalid
		}
		seen := map[string]bool{}
		for _, repo := range g.Repositories {
			key := strings.ToLower(repo)
			if !literal.MatchString(repo) || repo == "." || repo == ".." || seen[key] || !ordinary(g.Owner, repo) {
				return nil, invalid
			}
			seen[key] = true
		}
		for k, v := range g.MaxPermissions {
			if !permission.MatchString(k) || (v != "read" && v != "write") {
				return nil, invalid
			}
		}
		for _, r := range p.Rules {
			if r.Caller != caller {
				continue
			}
			for _, a := range r.Allow {
				if reflect.DeepEqual(a, g) {
					return nil, invalid
				}
			}
		}
	} else if edit.Grant != nil {
		return nil, invalid
	}
	switch edit.Action {
	case "add":
		if edit.Rule != 0 || edit.Entry != 0 {
			return nil, invalid
		}
		i := slices.IndexFunc(p.Rules, func(r authz.Rule) bool { return r.Caller == caller })
		if i < 0 {
			p.Rules = append(p.Rules, authz.Rule{Caller: caller, Allow: []Grant{g}})
		} else {
			p.Rules[i].Allow = append(p.Rules[i].Allow, g)
		}
	case "replace", "revoke":
		i, j := edit.Rule-1, edit.Entry-1
		if i < 0 || i >= len(p.Rules) || p.Rules[i].Caller != caller || j < 0 || j >= len(p.Rules[i].Allow) {
			return nil, invalid
		}
		r := &p.Rules[i]
		if edit.Action == "replace" {
			r.Allow[j] = g
		} else {
			r.Allow = slices.Delete(r.Allow, j, j+1)
			if len(r.Allow) == 0 {
				p.Rules = slices.Delete(p.Rules, i, i+1)
			}
		}
	default:
		return nil, invalid
	}
	if p.Validate() != nil {
		return nil, invalid
	}
	return yaml.Marshal(p)
}
