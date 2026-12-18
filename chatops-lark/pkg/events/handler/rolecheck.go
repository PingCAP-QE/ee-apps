package handler

import (
	"context"
	"strings"

	"github.com/rs/zerolog/log"
)

// Role gate for commands that perform administrative operations on GitHub.
//
// /cherry-pick-invite grants a collaborator write access to a bot fork, which
// is an administrative act: it needs `administration: write` on the repository
// and adds a person to it. Before this gate every member of the Lark tenant
// could run it.
//
// The gate follows the same rollout as tibuild's authorization middleware: it
// starts "off" (current behaviour), then "observe" records the decision without
// blocking so the allow-list can be filled from real traffic, and "enforce"
// denies. An empty allow-list denies everybody in "enforce": the check is
// fail-closed, so a missing configuration closes the door instead of opening it.

// RoleModes are the accepted values of a command's mode.
const (
	RoleModeOff     = "off"
	RoleModeObserve = "observe"
	RoleModeEnforce = "enforce"
)

// RoleDecision is the outcome of one role check.
type RoleDecision struct {
	// Allowed reports whether the command may run.
	Allowed bool
	// Enforced reports whether a denial must be returned to the sender. It is
	// false in "off" and "observe", where the command still runs.
	Enforced bool
	// Reason explains a denial in one short phrase, safe to show the sender.
	Reason string
}

// withCommandActor stores the sender on the context so the handler can gate
// the command on who sent it, not only on what they asked for.
func withCommandActor(ctx context.Context, actor *CommandActor) context.Context {
	if actor == nil {
		return ctx
	}
	return context.WithValue(ctx, ctxKeyCommandActor, actor)
}

// commandActorFromContext returns the sender recorded by the setup function.
func commandActorFromContext(ctx context.Context) *CommandActor {
	actor, _ := ctx.Value(ctxKeyCommandActor).(*CommandActor)
	return actor
}

// decideRole answers whether actor may run a command guarded by mode and
// allowed.
func decideRole(mode string, allowed []string, actor *CommandActor) RoleDecision {
	switch strings.ToLower(strings.TrimSpace(mode)) {
	case "", RoleModeOff:
		return RoleDecision{Allowed: true}
	case RoleModeObserve, RoleModeEnforce:
	default:
		// An unknown mode must not silently open an administrative command.
		return RoleDecision{
			Allowed:  false,
			Enforced: true,
			Reason:   "command role gate is misconfigured",
		}
	}

	enforced := strings.EqualFold(strings.TrimSpace(mode), RoleModeEnforce)
	denied := RoleDecision{
		Allowed:  false,
		Enforced: enforced,
		Reason:   "only listed operators may run this command",
	}
	if actor == nil || (actor.Email == "" && actor.OpenID == "") {
		return denied
	}
	for _, candidate := range allowed {
		candidate = strings.TrimSpace(candidate)
		if candidate == "" {
			continue
		}
		if strings.EqualFold(candidate, actor.Email) || candidate == actor.OpenID {
			return RoleDecision{Allowed: true}
		}
	}
	return denied
}

// requireRole runs decideRole and records the decision. In "observe" it logs
// the would-be denial and lets the command through; in "enforce" it returns the
// reason so the caller can refuse.
func requireRole(command, mode string, allowed []string, actor *CommandActor) (string, bool) {
	decision := decideRole(mode, allowed, actor)
	if decision.Allowed {
		return "", true
	}
	event := log.Warn().
		Str("command", command).
		Str("mode", mode).
		Bool("enforced", decision.Enforced).
		Str("reason", decision.Reason)
	if actor == nil {
		event = event.Str("sender", "unresolved")
	} else {
		event = event.Str("sender_email", actor.Email).Str("sender_open_id", actor.OpenID)
	}
	event.Msg("command denied by role gate")
	if decision.Enforced {
		return decision.Reason, false
	}
	return "", true
}

// roleGate carries the role configuration of one command from its setup
// function (which receives the config) to its handler (which does not).
type roleGate struct {
	Command string
	Mode    string
	Allowed []string
}

func withRoleGate(ctx context.Context, gate roleGate) context.Context {
	return context.WithValue(ctx, ctxKeyRoleGate, gate)
}

func roleGateFromContext(ctx context.Context) (roleGate, bool) {
	gate, ok := ctx.Value(ctxKeyRoleGate).(roleGate)
	return gate, ok
}
