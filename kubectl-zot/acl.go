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
	Users      []string    `yaml:"users,omitempty"`
	Groups     []string    `yaml:"groups,omitempty"`
	Actions    []string    `yaml:"actions"`
	Conditions []Condition `yaml:"conditions,omitempty"`
}

type Condition struct {
	Expression string `yaml:"expression"`
	Message    string `yaml:"message,omitempty"`
}

var memberPattern = regexp.MustCompile(`^[^[:cntrl:]*?\[\]]+$`)

var roles = map[string][]string{"reader": {"read"}, "writer": {"read", "create", "update"}, "maintainer": {"read", "create", "update", "delete"}}
var namePattern = regexp.MustCompile("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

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

// member returns the display and lookup key. The empty string denotes an
// invalid subject, including policies with both users and groups.
func (p Policy) member() string {
	var name string
	switch {
	case p.Users == nil && len(p.Groups) == 1:
		name = p.Groups[0]
	case p.Groups == nil && len(p.Users) == 1:
		name = p.Users[0]
	default:
		return ""
	}
	if strings.TrimSpace(name) != name || !memberPattern.MatchString(name) {
		return ""
	}
	if p.Groups != nil {
		return "group:" + name
	}
	// Escape only display labels that could collide with a group or another user.
	if strings.HasPrefix(name, "group:") || strings.HasPrefix(name, "user:") {
		return "user:" + name
	}
	return name
}

// Existing conditions are opaque to the plugin. Zot verifies their expressions.
func (p Policy) validConditions() bool {
	if p.Conditions != nil && len(p.Conditions) == 0 {
		return false
	}
	for _, c := range p.Conditions {
		if strings.TrimSpace(c.Expression) == "" {
			return false
		}
	}
	return true
}

func (p Policy) role() string {
	for k, a := range roles {
		if slices.Equal(a, p.Actions) {
			return k
		}
	}
	return ""
}

// yaml.v3 drops nulls in slices and resolves aliases before validating typed
// policies. Reject these forms before a write could normalize a malformed grant.
func checkNodes(n *yaml.Node) error {
	if n.Tag == "!!null" || n.Tag == "!!merge" || n.Kind == yaml.AliasNode {
		return fmt.Errorf("unexpected null, merge or alias in ACL at line %d", n.Line)
	}
	for _, child := range n.Content {
		if err := checkNodes(child); err != nil {
			return err
		}
	}
	return nil
}

func decode(raw string) (*Document, error) {
	var doc yaml.Node
	if err := yaml.Unmarshal([]byte(raw), &doc); err != nil {
		return nil, err
	}
	if err := checkNodes(&doc); err != nil {
		return nil, err
	}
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
			member := p.member()
			if member == "" || seen[member] || p.role() == "" || !p.validConditions() {
				return nil, fmt.Errorf("invalid or duplicate member in %s", k)
			}
			seen[member] = true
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
	var p Policy
	switch {
	case o.user != "" && o.group == "":
		p.Users = []string{o.user}
	case o.group != "" && o.user == "":
		p.Groups = []string{o.group}
	default:
		return fmt.Errorf("provide exactly one of --user or --group")
	}
	member := p.member()
	if member == "" {
		return fmt.Errorf("expected an exact Zot username or group name without wildcards, control characters or surrounding whitespace")
	}
	i := slices.IndexFunc(r.Policies, func(existing Policy) bool { return existing.member() == member })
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
	p.Actions = a
	if i < 0 {
		if o.op != "add" {
			return fmt.Errorf("unknown member")
		}
		r.Policies = append(r.Policies, p)
	} else {
		if o.op == "add" && r.Policies[i].role() != o.role {
			return fmt.Errorf("member already exists, use set-role")
		}
		// Preserve any conditions supplied by the registry administrator.
		r.Policies[i].Actions = a
	}
	return nil
}
func (r *Rule) retired() bool { return r.Anonymous == nil && len(r.Policies) == 0 }
