package authz

import (
	"errors"
	"fmt"
	"testing"
)

func testPolicy(max map[string]string) *Policy {
	return &Policy{Rules: []Rule{{
		Caller: Caller{Namespace: "ci", ServiceAccount: "checkout"},
		Allow: []Allow{{
			Owner:          "example-org",
			Repositories:   []string{"example-repo", "another-repo"},
			MaxPermissions: max,
		}},
	}}}
}

func TestAuthorize(t *testing.T) {
	caller := Caller{Namespace: "ci", ServiceAccount: "checkout"}

	t.Run("default read permission", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		decision, err := policy.Authorize(caller, "example-org", "example-repo", nil, nil)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if decision.Permissions["contents"] != "read" || decision.RestrictToRepository {
			t.Fatalf("expected unrestricted contents=read, got %#v", decision)
		}
	})

	t.Run("explicit read", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		if _, err := policy.Authorize(caller, "example-org", "example-repo", []string{"example-repo"}, map[string]string{"contents": "read"}); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
	})

	t.Run("write over read maximum", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(caller, "example-org", "example-repo", nil, map[string]string{"contents": "write"})
		if !errors.Is(err, ErrPermissionNotAllowed) {
			t.Fatalf("expected ErrPermissionNotAllowed, got %v", err)
		}
	})

	t.Run("unknown permission", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(caller, "example-org", "example-repo", nil, map[string]string{"pull_requests": "read"})
		if !errors.Is(err, ErrPermissionNotAllowed) {
			t.Fatalf("expected ErrPermissionNotAllowed, got %v", err)
		}
	})

	t.Run("invalid permission level", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(caller, "example-org", "example-repo", nil, map[string]string{"contents": "admin"})
		if !errors.Is(err, ErrPermissionNotAllowed) {
			t.Fatalf("expected ErrPermissionNotAllowed, got %v", err)
		}
	})

	t.Run("repository not allowed", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(caller, "example-org", "tools-repo", nil, nil)
		if !errors.Is(err, ErrRepositoryNotAllowed) {
			t.Fatalf("expected ErrRepositoryNotAllowed, got %v", err)
		}
	})

	t.Run("narrowing repository not allowed", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(caller, "example-org", "example-repo", []string{"example-repo", "tools-repo"}, nil)
		if !errors.Is(err, ErrRepositoryNotAllowed) {
			t.Fatalf("expected ErrRepositoryNotAllowed, got %v", err)
		}
	})

	t.Run("caller mismatch", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(Caller{Namespace: "default", ServiceAccount: "checkout"}, "example-org", "example-repo", nil, nil)
		if !errors.Is(err, ErrCallerNotAllowed) {
			t.Fatalf("expected ErrCallerNotAllowed, got %v", err)
		}
	})

	t.Run("owner mismatch", func(t *testing.T) {
		policy := testPolicy(map[string]string{"contents": "read"})
		_, err := policy.Authorize(caller, "pingcap", "tidb", nil, nil)
		if !errors.Is(err, ErrCallerNotAllowed) {
			t.Fatalf("expected ErrCallerNotAllowed, got %v", err)
		}
	})

	t.Run("wildcard repositories", func(t *testing.T) {
		policy := &Policy{Rules: []Rule{{
			Caller: caller,
			Allow: []Allow{{
				Owner:          "example-org",
				Repositories:   []string{"*"},
				MaxPermissions: map[string]string{"contents": "read"},
			}},
		}}}
		if _, err := policy.Authorize(caller, "example-org", "anything", []string{"anything", "another"}, nil); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
	})

	t.Run("wildcard owner", func(t *testing.T) {
		policy := &Policy{Rules: []Rule{{
			Caller: caller,
			Allow: []Allow{{
				Owner:          "*",
				Repositories:   []string{"*"},
				MaxPermissions: map[string]string{"members": "read"},
			}},
		}}}
		if _, err := policy.Authorize(caller, "pingcap", "tidb", nil, map[string]string{"members": "read"}); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
	})
}

func TestAuthorizeAdditiveAllow(t *testing.T) {
	caller := Caller{Namespace: "ci", ServiceAccount: "checkout"}

	specificPolicy := &Policy{Rules: []Rule{{
		Caller: caller,
		Allow: []Allow{
			{
				Owner:          "pingcap",
				Repositories:   []string{"tidb", "tiflow", "tiflash"},
				MaxPermissions: map[string]string{"contents": "write", "pull_requests": "read"},
			},
			{
				Owner:          "pingcap",
				Repositories:   []string{"ticdc", "ng-monitoring"},
				MaxPermissions: map[string]string{"contents": "read"},
			},
		},
	}}}

	wildcardPolicy := &Policy{Rules: []Rule{{
		Caller: caller,
		Allow: []Allow{
			{
				Owner:          "pingcap",
				Repositories:   []string{"tidb"},
				MaxPermissions: map[string]string{"contents": "write"},
			},
			{
				Owner:          "pingcap",
				Repositories:   []string{"ticdc"},
				MaxPermissions: map[string]string{"contents": "read"},
			},
			{
				Owner:          "*",
				Repositories:   []string{"*"},
				MaxPermissions: map[string]string{"members": "read"},
			},
		},
	}}}

	tests := []struct {
		name    string
		policy  *Policy
		owner   string
		repo    string
		narrow  []string
		perms   map[string]string
		wantErr error
	}{
		{
			name:   "read-only repo read",
			policy: specificPolicy,
			owner:  "pingcap",
			repo:   "ticdc",
			perms:  map[string]string{"contents": "read"},
		},
		{
			name:    "read-only repo write denied",
			policy:  specificPolicy,
			owner:   "pingcap",
			repo:    "ticdc",
			perms:   map[string]string{"contents": "write"},
			wantErr: ErrPermissionNotAllowed,
		},
		{
			name:   "write repo read",
			policy: specificPolicy,
			owner:  "pingcap",
			repo:   "tidb",
			perms:  map[string]string{"contents": "read"},
		},
		{
			name:   "write repo write",
			policy: specificPolicy,
			owner:  "pingcap",
			repo:   "tidb",
			perms:  map[string]string{"contents": "write"},
		},
		{
			name:    "unlisted repo denied",
			policy:  specificPolicy,
			owner:   "pingcap",
			repo:    "unlisted",
			perms:   map[string]string{"contents": "read"},
			wantErr: ErrRepositoryNotAllowed,
		},
		{
			name:   "narrowed read-only repo",
			policy: specificPolicy,
			owner:  "pingcap",
			repo:   "ticdc",
			narrow: []string{"ticdc"},
			perms:  map[string]string{"contents": "read"},
		},
		{
			name:    "narrowed mixed repo denied",
			policy:  specificPolicy,
			owner:   "pingcap",
			repo:    "tidb",
			narrow:  []string{"tidb", "ticdc"},
			perms:   map[string]string{"contents": "read"},
			wantErr: ErrRepositoryNotAllowed,
		},
		{
			name:   "wildcard fallback after same-owner mismatch",
			policy: wildcardPolicy,
			owner:  "pingcap",
			repo:   "unlisted",
			perms:  map[string]string{"members": "read"},
		},
		{
			name:    "wildcard permission still enforced",
			policy:  wildcardPolicy,
			owner:   "pingcap",
			repo:    "unlisted",
			perms:   map[string]string{"contents": "read"},
			wantErr: ErrPermissionNotAllowed,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := tt.policy.Authorize(caller, tt.owner, tt.repo, tt.narrow, tt.perms)
			if tt.wantErr == nil {
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				return
			}
			if !errors.Is(err, tt.wantErr) {
				t.Fatalf("expected %v, got %v", tt.wantErr, err)
			}
		})
	}
}

func TestPolicyValidate(t *testing.T) {
	tests := []struct {
		name   string
		policy *Policy
	}{
		{name: "nil", policy: nil},
		{name: "no rules", policy: &Policy{}},
		{name: "missing caller", policy: &Policy{Rules: []Rule{{Allow: []Allow{{Owner: "x", MaxPermissions: map[string]string{"contents": "read"}}}}}}},
		{name: "missing allow", policy: &Policy{Rules: []Rule{{Caller: Caller{Namespace: "ns", ServiceAccount: "sa"}}}}},
		{name: "missing owner", policy: &Policy{Rules: []Rule{{Caller: Caller{Namespace: "ns", ServiceAccount: "sa"}, Allow: []Allow{{MaxPermissions: map[string]string{"contents": "read"}}}}}}},
		{name: "missing permissions", policy: &Policy{Rules: []Rule{{Caller: Caller{Namespace: "ns", ServiceAccount: "sa"}, Allow: []Allow{{Owner: "x"}}}}}},
		{name: "bad permission", policy: &Policy{Rules: []Rule{{Caller: Caller{Namespace: "ns", ServiceAccount: "sa"}, Allow: []Allow{{Owner: "x", MaxPermissions: map[string]string{"contents": "admin"}}}}}}},
		{name: "empty repository", policy: &Policy{Rules: []Rule{{Caller: Caller{Namespace: "ns", ServiceAccount: "sa"}, Allow: []Allow{{Owner: "x", Repositories: []string{""}, MaxPermissions: map[string]string{"contents": "read"}}}}}}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if err := tt.policy.Validate(); err == nil {
				t.Fatal("expected an error")
			}
		})
	}

	t.Run("normalizes keys", func(t *testing.T) {
		policy := testPolicy(map[string]string{" Contents ": "READ"})
		if err := policy.Validate(); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if policy.Rules[0].Allow[0].MaxPermissions["contents"] != "read" {
			t.Fatalf("unexpected normalized permissions: %#v", policy.Rules[0].Allow[0].MaxPermissions)
		}
	})
}

func TestAuthorizeRepositoryRestrictions(t *testing.T) {
	caller := Caller{Namespace: "ci", ServiceAccount: "checkout"}
	broad := Allow{Owner: "*", Repositories: []string{"*"}, MaxPermissions: map[string]string{"contents": "write", "members": "read", "pull_requests": "read"}}
	for _, separateRules := range []bool{false, true} {
		for _, restrictedFirst := range []bool{false, true} {
			for _, tc := range []struct {
				name, owner, grantOwner string
				repos, grantRepos       []string
				perms                   map[string]string
				otherCaller             bool
				wantRestricted          bool
				wantErr                 error
			}{
				{name: "default read", wantRestricted: true},
				{name: "write granted only by broader entry", perms: map[string]string{"contents": "write"}, wantRestricted: true},
				{name: "extra repo covered only by broader entry", repos: []string{"example-repo", "another-repo"}, wantErr: ErrRepositoryNotAllowed},
				{name: "organization permission only", perms: map[string]string{"members": "read"}, wantErr: ErrPermissionNotAllowed},
				{name: "mixed permissions", perms: map[string]string{"contents": "read", "members": "read"}, wantErr: ErrPermissionNotAllowed},
				{name: "other repository permission", perms: map[string]string{"pull_requests": "read"}, wantErr: ErrPermissionNotAllowed},
				{name: "wildcard owner", grantOwner: "*", wantRestricted: true},
				{name: "wildcard repositories", grantRepos: []string{"*"}, wantRestricted: true},
				{name: "empty repositories", grantRepos: []string{}, wantRestricted: true},
				{name: "other target unaffected", grantRepos: []string{"another-repo"}, repos: []string{"example-repo", "another-repo"}, perms: map[string]string{"members": "read"}},
				{name: "other owner unaffected", owner: "another-org", perms: map[string]string{"members": "read"}},
				{name: "other caller unaffected", otherCaller: true, perms: map[string]string{"members": "read"}},
				{name: "case insensitive target", repos: []string{" EXAMPLE-REPO ", "example-repo"}, grantOwner: "EXAMPLE-ORG", grantRepos: []string{"EXAMPLE-REPO"}, wantRestricted: true},
			} {
				t.Run(fmt.Sprintf("%s/separate-rules=%t/restricted-first=%t", tc.name, separateRules, restrictedFirst), func(t *testing.T) {
					grant := Allow{Owner: tc.grantOwner, Repositories: tc.grantRepos, MaxPermissions: map[string]string{"contents": "read"}, RestrictToRepository: true}
					if grant.Owner == "" {
						grant.Owner = "example-org"
					}
					if grant.Repositories == nil {
						grant.Repositories = []string{"example-repo"}
					}
					allows := []Allow{broad, grant}
					if restrictedFirst {
						allows = []Allow{grant, broad}
					}
					policy := &Policy{Rules: []Rule{{Caller: caller, Allow: allows}}}
					if separateRules || tc.otherCaller {
						policy.Rules = []Rule{{Caller: caller, Allow: allows[:1]}, {Caller: caller, Allow: allows[1:]}}
					}
					if tc.otherCaller {
						index := 1
						if restrictedFirst {
							index = 0
						}
						policy.Rules[index].Caller.ServiceAccount = "someone-else"
					}
					if err := policy.Validate(); err != nil {
						t.Fatal(err)
					}
					owner := tc.owner
					if owner == "" {
						owner = "example-org"
					}
					decision, err := policy.Authorize(caller, owner, "example-repo", tc.repos, tc.perms)
					if !errors.Is(err, tc.wantErr) {
						t.Fatalf("Authorize = %#v, %v, want %v", decision, err, tc.wantErr)
					}
					if err != nil {
						return
					}
					if decision.RestrictToRepository != tc.wantRestricted {
						t.Fatalf("decision = %#v, want restricted=%t", decision, tc.wantRestricted)
					}
				})
			}
		}
	}
}

func TestAuthorizeDoesNotCombinePermissionGrants(t *testing.T) {
	for _, restricted := range []bool{false, true} {
		policy := testPolicy(map[string]string{"contents": "read"})
		policy.Rules[0].Allow[0].RestrictToRepository = restricted
		policy.Rules[0].Allow = append(policy.Rules[0].Allow, Allow{Owner: "*", MaxPermissions: map[string]string{"members": "read"}})
		_, err := policy.Authorize(policy.Rules[0].Caller, "example-org", "example-repo", nil, map[string]string{"contents": "read", "members": "read"})
		if !errors.Is(err, ErrPermissionNotAllowed) {
			t.Fatalf("restricted=%t: combined separate grants: %v", restricted, err)
		}
	}
}
