package main

import (
	"fmt"
	"gopkg.in/yaml.v3"
	"io"
	"regexp"
	"slices"
	"strings"
)

type Document struct {
	HTTP struct {
		Access struct {
			Repos map[string]*Rule `yaml:"repositories"`
		} `yaml:"accessControl"`
	} `yaml:"http"`
}
type Rule struct {
	// nil denotes a retired namespace. Keep its explicit deny rule.
	Default   []string  `yaml:"defaultPolicy,omitempty"`
	Anonymous *[]string `yaml:"anonymousPolicy,omitempty"`
	Policies  []Policy  `yaml:"policies"`
}
type Policy struct {
	Users   []string `yaml:"users"`
	Actions []string `yaml:"actions"`
}

var roles = map[string][]string{"reader": {"read"}, "writer": {"read", "create", "update"}, "maintainer": {"read", "create", "update", "delete"}}
var namePattern = regexp.MustCompile("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
var emailPattern = regexp.MustCompile("^[^[:space:]@]+@[^[:space:]@]+$")

const projectPrefix = "projects/"

func validName(n string) bool {
	for _, segment := range strings.Split(n, "/") {
		if !namePattern.MatchString(segment) {
			return false
		}
	}
	return true
}
func projectKey(name string) string { return projectPrefix + name + "/**" }

func validRuleKey(key string, rule *Rule) bool {
	if !strings.HasSuffix(key, "/**") || rule == nil {
		return false
	}
	name := strings.TrimSuffix(key, "/**")
	if strings.HasPrefix(name, projectPrefix) {
		return validName(strings.TrimPrefix(name, projectPrefix))
	}
	// Old top-level prefixes may only remain as deny tombstones. Never allow
	// an old client or restored backup to grant access outside projects/.
	return namePattern.MatchString(name) && name != "projects" && name != "personal" && name != "mirrors" &&
		!strings.HasPrefix(name, "ttl-") && rule.retired() && rule.Default == nil
}
func (p Policy) role() string {
	for k, a := range roles {
		if slices.Equal(a, p.Actions) {
			return k
		}
	}
	return ""
}
func decode(raw string) (*Document, error) {
	dec := yaml.NewDecoder(strings.NewReader(raw))
	dec.KnownFields(true)
	d := new(Document)
	if err := dec.Decode(d); err != nil {
		return nil, err
	}
	if dec.Decode(new(any)) != io.EOF || d.HTTP.Access.Repos == nil {
		return nil, fmt.Errorf("expected one ACL document with repositories")
	}
	for k, r := range d.HTTP.Access.Repos {
		if !validRuleKey(k, r) || r.Policies == nil || !r.validVisibility() {
			return nil, fmt.Errorf("invalid project rule %q", k)
		}
		seen := map[string]bool{}
		for _, p := range r.Policies {
			if len(p.Users) != 1 || !emailPattern.MatchString(p.Users[0]) || seen[p.Users[0]] || p.role() == "" {
				return nil, fmt.Errorf("invalid or duplicate member in %s", k)
			}
			seen[p.Users[0]] = true
		}
	}
	return d, nil
}
func (r *Rule) validVisibility() bool {
	if r.Anonymous == nil {
		return len(r.Policies) == 0 && len(r.Default) == 0
	}
	return slices.Equal(*r.Anonymous, r.Default) && (len(r.Default) == 0 || slices.Equal(r.Default, []string{"read"}))
}
func (r *Rule) visibility() string {
	if r.Anonymous != nil && len(*r.Anonymous) > 0 {
		return "public"
	}
	return "private"
}
func (r *Rule) setVisibility(v string) error {
	switch v {
	case "public":
		r.Default = []string{"read"}
		r.Anonymous = &[]string{"read"}
	case "private":
		r.Default = nil
		r.Anonymous = &[]string{}
	default:
		return fmt.Errorf("expected public or private")
	}
	return nil
}
func (o options) change(d *Document) error {
	if !validName(o.name) {
		return fmt.Errorf("invalid or reserved project %q", o.name)
	}
	repos := d.HTTP.Access.Repos
	key := projectKey(o.name)
	r, exists := repos[key]
	if o.op == "create" {
		if exists {
			return fmt.Errorf("namespace already exists or is retired")
		}
		r = &Rule{Anonymous: &[]string{}, Policies: []Policy{}}
		repos[key] = r
		if o.public {
			return r.setVisibility("public")
		}
		return nil
	}
	if !exists || r.retired() {
		return fmt.Errorf("unknown or retired project %s", o.name)
	}
	switch o.op {
	case "delete":
		repos[key] = &Rule{Policies: []Policy{}}
		return nil
	case "set-visibility":
		return r.setVisibility(o.visibility)
	}
	if !emailPattern.MatchString(o.user) {
		return fmt.Errorf("provide --user with an email address")
	}
	i := slices.IndexFunc(r.Policies, func(p Policy) bool { return p.Users[0] == o.user })
	if o.op == "remove" {
		if i >= 0 {
			r.Policies = slices.Delete(r.Policies, i, i+1)
		}
		return nil
	}
	a, ok := roles[o.role]
	if !ok {
		return fmt.Errorf("choose --role reader, writer or maintainer")
	}
	p := Policy{[]string{o.user}, a}
	if i < 0 {
		if o.op != "add" {
			return fmt.Errorf("unknown member")
		}
		r.Policies = append(r.Policies, p)
	} else {
		if o.op == "add" && r.Policies[i].role() != o.role {
			return fmt.Errorf("member already exists, use set-role")
		}
		r.Policies[i] = p
	}
	return nil
}
func (r *Rule) retired() bool { return r.Anonymous == nil && len(r.Policies) == 0 }
