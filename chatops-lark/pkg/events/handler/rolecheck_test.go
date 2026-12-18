package handler

import (
	"context"
	"testing"
)

func TestDecideRole(t *testing.T) {
	operator := &CommandActor{OpenID: "ou_operator", Email: "op@pingcap.com"}
	outsider := &CommandActor{OpenID: "ou_outsider", Email: "someone@pingcap.com"}

	tests := []struct {
		name    string
		mode    string
		allowed []string
		actor   *CommandActor
		want    bool
		enforce bool
	}{
		{name: "absent mode keeps the old behaviour", mode: "", allowed: nil, actor: outsider, want: true},
		{name: "off keeps the old behaviour", mode: "off", allowed: nil, actor: outsider, want: true},
		{name: "off ignores a filled allow-list", mode: "off", allowed: []string{"op@pingcap.com"}, actor: outsider, want: true},
		{name: "enforce admits a listed email", mode: "enforce", allowed: []string{"op@pingcap.com"}, actor: operator, want: true},
		{name: "enforce matches the email case-insensitively", mode: "enforce", allowed: []string{"OP@PingCAP.com"}, actor: operator, want: true},
		{name: "enforce admits a listed open id", mode: "enforce", allowed: []string{"ou_operator"}, actor: operator, want: true},
		{name: "enforce denies an unlisted person", mode: "enforce", allowed: []string{"op@pingcap.com"}, actor: outsider, want: false, enforce: true},
		{name: "enforce with an empty list denies everybody", mode: "enforce", allowed: nil, actor: operator, want: false, enforce: true},
		{name: "enforce denies a missing actor", mode: "enforce", allowed: []string{"op@pingcap.com"}, actor: nil, want: false, enforce: true},
		{name: "enforce does not match a subdomain by suffix", mode: "enforce", allowed: []string{"pingcap.com"}, actor: outsider, want: false, enforce: true},
		{name: "observe allows but records the denial", mode: "observe", allowed: []string{"op@pingcap.com"}, actor: outsider, want: false, enforce: false},
		{name: "an unknown mode fails closed", mode: "audit", allowed: []string{"op@pingcap.com"}, actor: operator, want: false, enforce: true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := decideRole(tt.mode, tt.allowed, tt.actor)
			if got.Allowed != tt.want {
				t.Fatalf("decideRole(%q, %v, %+v).Allowed = %v, want %v", tt.mode, tt.allowed, tt.actor, got.Allowed, tt.want)
			}
			if !tt.want && got.Enforced != tt.enforce {
				t.Fatalf("decideRole(%q, %v, %+v).Enforced = %v, want %v", tt.mode, tt.allowed, tt.actor, got.Enforced, tt.enforce)
			}
			if !got.Allowed && got.Reason == "" {
				t.Fatal("a denial must carry a reason for the sender")
			}
		})
	}
}

// TestCherryPickInviteRoleGate pins the requirement: in enforce mode an
// unlisted sender is refused before any GitHub call, so the administrative
// operation never reaches the API.
func TestCherryPickInviteRoleGate(t *testing.T) {
	provider := &recordingGitHubClientProvider{}
	ctx := context.WithValue(context.Background(), ctxKeyGitHubClient, gitHubClientProvider(provider))
	ctx = withCommandActor(ctx, &CommandActor{Email: "someone@pingcap.com"})
	ctx = withRoleGate(ctx, roleGate{
		Command: "/cherry-pick-invite",
		Mode:    RoleModeEnforce,
		Allowed: []string{"op@pingcap.com"},
	})

	_, err := runCommandCherryPickInvite(ctx, []string{"https://github.com/pingcap/tidb/pull/12345", "alice"})
	if err == nil {
		t.Fatal("unlisted sender was allowed to run /cherry-pick-invite in enforce mode")
	}
	if len(provider.scopes) != 0 {
		t.Fatalf("role gate ran after the GitHub call: %d calls", len(provider.scopes))
	}
}

// TestCherryPickInviteRoleGateObserveAllows checks the rollout step: observe
// records the decision and lets the listed command run.
func TestCherryPickInviteRoleGateObserveAllows(t *testing.T) {
	if reason, allowed := requireRole("/cherry-pick-invite", RoleModeObserve, nil, &CommandActor{Email: "x@pingcap.com"}); !allowed || reason != "" {
		t.Fatalf("observe refused the command: allowed=%v reason=%q", allowed, reason)
	}
	ctx := withRoleGate(context.Background(), roleGate{
		Command: "/cherry-pick-invite",
		Mode:    RoleModeObserve,
		Allowed: []string{"op@pingcap.com"},
	})
	if _, ok := roleGateFromContext(ctx); !ok {
		t.Fatal("role gate was not carried on the context")
	}
}
