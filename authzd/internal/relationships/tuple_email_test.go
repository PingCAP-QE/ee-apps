package relationships

import "testing"

func TestWorkspaceEmailTupleSyntax(t *testing.T) {
	for _, user := range []string{
		"user:google/email/@example.com", "user:google/email/alice@",
		"user:google/email/a@@example.com", "user:google/email/a b@example.com",
		"user:google/email/a@example.com#member", "user:google/email/a@example.com:other",
		"user:google/email/*@example.com", "user:google/email/alice",
		"user:google/email/Alice@example.com", "user:google/email/a@bad..example.com",
		"user:google/sub/a@example.com", "workload:google/email/a@example.com",
	} {
		if ValidateTuple(Tuple{User: user, Relation: "browser_builder", Object: "tibuild_scenario:gsa"}) == nil {
			t.Errorf("accepted invalid principal %q", user)
		}
	}
}
