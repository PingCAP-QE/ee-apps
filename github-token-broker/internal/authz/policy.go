package authz

import (
	"errors"
	"fmt"
	"path"
	"strings"
)

var (
	// ErrCallerNotAllowed is returned when the caller has no matching policy rule.
	ErrCallerNotAllowed = errors.New("caller is not allowed")
	// ErrRepositoryNotAllowed is returned when the request targets a repository
	// that the caller's policy does not permit.
	ErrRepositoryNotAllowed = errors.New("repository is not allowed")
	// ErrPermissionNotAllowed is returned when the request asks for a permission
	// that the caller's policy does not permit.
	ErrPermissionNotAllowed = errors.New("permission is not allowed")
)

// Caller identifies a Kubernetes workload allowed to request tokens.
type Caller struct {
	Namespace      string `yaml:"namespace" json:"namespace"`
	ServiceAccount string `yaml:"service_account" json:"serviceAccount"`
}

// Allow is a single owner/repositories/permissions grant for a caller.
type Allow struct {
	Owner string `yaml:"owner" json:"owner"`
	// Repositories must list names or glob patterns. Patterns authorize only the
	// target; extra repositories must be named literally. An empty list is invalid.
	Repositories   []string          `yaml:"repositories,omitempty" json:"repositories,omitempty"`
	MaxPermissions map[string]string `yaml:"max_permissions" json:"maxPermissions"`
}

// Rule binds a caller to a set of grants.
type Rule struct {
	Caller Caller  `yaml:"caller" json:"caller"`
	Allow  []Allow `yaml:"allow" json:"allow"`
}

// Policy is the complete authorization policy. Access is denied by default.
type Policy struct {
	Rules []Rule `yaml:"rules" json:"rules"`
}

// Validate checks the policy for structural errors.
func (p *Policy) Validate() error {
	if p == nil || len(p.Rules) == 0 {
		return errors.New("policy must contain at least one rule")
	}
	for i := range p.Rules {
		rule := &p.Rules[i]
		if strings.TrimSpace(rule.Caller.Namespace) == "" || strings.TrimSpace(rule.Caller.ServiceAccount) == "" {
			return fmt.Errorf("policy rule %d: caller namespace and service_account are required", i)
		}
		if len(rule.Allow) == 0 {
			return fmt.Errorf("policy rule %d: at least one allow entry is required", i)
		}
		for j := range rule.Allow {
			allow := &rule.Allow[j]
			if strings.TrimSpace(allow.Owner) == "" {
				return fmt.Errorf("policy rule %d allow %d: owner is required", i, j)
			}
			if len(allow.Repositories) == 0 {
				return fmt.Errorf("policy rule %d allow %d: repositories must not be empty", i, j)
			}
			if len(allow.MaxPermissions) == 0 {
				return fmt.Errorf("policy rule %d allow %d: max_permissions is required", i, j)
			}
			normalized := map[string]string{}
			for key, level := range allow.MaxPermissions {
				k := normalizeKey(key)
				v := strings.ToLower(strings.TrimSpace(level))
				if k == "" {
					return fmt.Errorf("policy rule %d allow %d: empty permission name", i, j)
				}
				if v != "read" && v != "write" {
					return fmt.Errorf("policy rule %d allow %d: permission %q must be read or write", i, j, key)
				}
				normalized[k] = v
			}
			allow.MaxPermissions = normalized
			for k, repo := range allow.Repositories {
				if strings.TrimSpace(repo) == "" {
					return fmt.Errorf("policy rule %d allow %d: empty repository name", i, j)
				}
				allow.Repositories[k] = strings.TrimSpace(repo)
				if strings.Contains(allow.Repositories[k], "/") {
					return fmt.Errorf("policy rule %d allow %d: repositories must be names or name patterns", i, j)
				}
				if _, err := path.Match(allow.Repositories[k], ""); err != nil {
					return fmt.Errorf("policy rule %d allow %d: invalid repositories pattern: %w", i, j, err)
				}
			}
		}
	}
	return nil
}

// Authorize evaluates the policy for a caller and a token request.
//
// The returned permissions are normalized and always non-empty. When the
// request omits permissions, it defaults to read-only contents access.
func (p *Policy) Authorize(caller Caller, owner, repository string, repositories []string, permissions map[string]string) (map[string]string, error) {
	perms := NormalizePermissions(permissions)
	for name, level := range perms {
		if level != "read" && level != "write" {
			return nil, fmt.Errorf("%w: %s=%s", ErrPermissionNotAllowed, name, level)
		}
	}

	var (
		callerMatched bool
		ownerMatched  bool
		repoMatched   bool
		repoErr       error
		permErr       error
	)
	for i := range p.Rules {
		rule := &p.Rules[i]
		if rule.Caller.Namespace != caller.Namespace || rule.Caller.ServiceAccount != caller.ServiceAccount {
			continue
		}
		callerMatched = true
		for j := range rule.Allow {
			allow := &rule.Allow[j]
			if allow.Owner != "*" && !strings.EqualFold(allow.Owner, owner) {
				continue
			}
			ownerMatched = true
			if err := checkRepositories(allow.Repositories, repository, repositories); err != nil {
				if repoErr == nil {
					repoErr = err
				}
				continue
			}
			repoMatched = true
			if err := checkPermissions(allow.MaxPermissions, perms); err != nil {
				if permErr == nil {
					permErr = err
				}
				continue
			}
			return perms, nil
		}
	}

	if !callerMatched || !ownerMatched {
		return nil, ErrCallerNotAllowed
	}
	if !repoMatched {
		if repoErr != nil {
			return nil, repoErr
		}
		return nil, fmt.Errorf("%w: %s", ErrRepositoryNotAllowed, repository)
	}
	if permErr != nil {
		return nil, permErr
	}
	return nil, ErrPermissionNotAllowed
}

// NormalizePermissions returns a copy of permissions with normalized keys and
// values. Empty input defaults to {"contents": "read"}.
func NormalizePermissions(permissions map[string]string) map[string]string {
	if len(permissions) == 0 {
		return map[string]string{"contents": "read"}
	}
	out := make(map[string]string, len(permissions))
	for key, level := range permissions {
		out[normalizeKey(key)] = strings.ToLower(strings.TrimSpace(level))
	}
	return out
}

func normalizeKey(key string) string {
	return strings.ToLower(strings.TrimSpace(key))
}

func checkRepositories(allowed []string, repository string, narrowed []string) error {
	if len(allowed) == 0 {
		return fmt.Errorf("%w: %s", ErrRepositoryNotAllowed, repository)
	}
	allowedSet := map[string]struct{}{}
	targetAllowed := false
	for _, name := range allowed {
		name = strings.ToLower(name)
		matched, err := path.Match(name, strings.ToLower(repository))
		if err != nil {
			return fmt.Errorf("%w: %s", ErrRepositoryNotAllowed, repository)
		}
		targetAllowed = targetAllowed || matched
		if !strings.ContainsAny(name, "*?[\\") {
			allowedSet[name] = struct{}{}
		}
	}

	if !targetAllowed {
		return fmt.Errorf("%w: %s", ErrRepositoryNotAllowed, repository)
	}
	for _, name := range narrowed {
		if strings.EqualFold(name, repository) {
			continue
		}
		if _, ok := allowedSet[strings.ToLower(name)]; !ok {
			return fmt.Errorf("%w: %s", ErrRepositoryNotAllowed, name)
		}
	}
	return nil
}

func checkPermissions(max map[string]string, requested map[string]string) error {
	for name, level := range requested {
		maxLevel, ok := max[name]
		if !ok {
			return fmt.Errorf("%w: %s", ErrPermissionNotAllowed, name)
		}
		if level == "write" && maxLevel != "write" {
			return fmt.Errorf("%w: %s=%s (max %s)", ErrPermissionNotAllowed, name, level, maxLevel)
		}
	}
	return nil
}
