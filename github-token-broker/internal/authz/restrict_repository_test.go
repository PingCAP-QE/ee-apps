package authz

import (
	"errors"
	"reflect"
	"testing"
)

func TestAuthorizeRepositoryRestrictions(t *testing.T) {
	caller := Caller{Namespace: "ci", ServiceAccount: "checkout"}
	broad := Allow{Owner: "*", Repositories: []string{"*"}, MaxPermissions: map[string]string{"contents": "write", "members": "read", "pull_requests": "read"}}
	for _, separateRules := range []bool{false, true} {
		for _, restrictedFirst := range []bool{false, true} {
			for _, tc := range []struct {
				name           string
				owner          string
				repos          []string
				perms          map[string]string
				grantOwner     string
				grantRepos     []string
				otherCaller    bool
				wantRestricted bool
				wantErr        error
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
				name := tc.name + "/same-rule"
				if separateRules {
					name = tc.name + "/separate-rules"
				}
				if restrictedFirst {
					name += "/restricted-first"
				} else {
					name += "/broad-first"
				}
				t.Run(name, func(t *testing.T) {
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
					if tc.wantErr != nil {
						if !errors.Is(err, tc.wantErr) {
							t.Fatalf("Authorize = %#v, %v, want %v", decision, err, tc.wantErr)
						}
						return
					}
					if err != nil {
						t.Fatal(err)
					}
					wantPerms := tc.perms
					if len(wantPerms) == 0 {
						wantPerms = map[string]string{"contents": "read"}
					}
					if decision.RestrictToRepository != tc.wantRestricted || !reflect.DeepEqual(decision.Permissions, wantPerms) {
						t.Fatalf("decision = %#v, want permissions=%v restricted=%t", decision, wantPerms, tc.wantRestricted)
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
