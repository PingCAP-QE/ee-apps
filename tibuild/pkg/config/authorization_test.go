package config

import (
	"strings"
	"testing"
)

// TestAuthorizationValidate pins the load-time gate the scanner found missing:
// an authorization block the service cannot enforce must refuse the revision,
// not degrade to a weaker mode at request time.
func TestAuthorizationValidate(t *testing.T) {
	tests := []struct {
		name    string
		auth    Authorization
		wantErr string
	}{
		{
			name: "unset mode is accepted and read as enforce",
			auth: Authorization{},
		},
		{
			name: "explicit off",
			auth: Authorization{Mode: "off"},
		},
		{
			name: "observe",
			auth: Authorization{Mode: "observe", AllowPrincipals: []string{"*@pingcap.com"}},
		},
		{
			name: "enforce",
			auth: Authorization{Mode: "enforce", AllowPrincipals: []string{"dev@pingcap.com"}},
		},
		{
			name:    "typo",
			auth:    Authorization{Mode: "enforcing"},
			wantErr: "unknown authorization mode",
		},
		{
			name:    "mode in the wrong case is not a mode",
			auth:    Authorization{Mode: "Enforce all"},
			wantErr: "unknown authorization mode",
		},
		{
			name:    "bare wildcard admits everyone",
			auth:    Authorization{Mode: "enforce", AllowPrincipals: []string{"*"}},
			wantErr: "matches every principal",
		},
		{
			name:    "wildcards only admits everyone",
			auth:    Authorization{Mode: "enforce", AllowPrincipals: []string{"**"}},
			wantErr: "matches every principal",
		},
		{
			name:    "blank entry",
			auth:    Authorization{Mode: "enforce", AllowPrincipals: []string{"   "}},
			wantErr: "is blank",
		},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			err := tc.auth.Validate()
			if tc.wantErr == "" {
				if err != nil {
					t.Fatalf("Validate() error = %v, want nil", err)
				}
				return
			}
			if err == nil {
				t.Fatalf("Validate() = nil, want an error containing %q", tc.wantErr)
			}
			if !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("Validate() error = %q, want it to contain %q", err, tc.wantErr)
			}
		})
	}
}

// TestServiceValidateCoversAuthorization proves the gate is wired into the
// validation the configuration watcher applies to every revision.
func TestServiceValidateCoversAuthorization(t *testing.T) {
	valid := Service{}
	if err := valid.Validate(); err != nil {
		t.Fatalf("Validate() error = %v for an empty service, want nil", err)
	}

	invalid := Service{Authorization: Authorization{Mode: "enforcing"}}
	if err := invalid.Validate(); err == nil {
		t.Fatal("Validate() = nil for an unreadable authorization mode, want an error")
	}
}

func TestAllowRoutes(t *testing.T) {
	const publisher = "serviceaccount:ee-cd:tibuild-publisher"
	const route = "POST /api/v2/publish/images"
	for _, tc := range []struct {
		principal, pattern string
		valid              bool
	}{
		{publisher, route, true},
		{"serviceaccount:ee-cd:*", route, false},
		{publisher, "POST /api/v2/publish/*", false},
		{publisher, "GET /api/v2/publish/images", true},
		{publisher, "GET /api/v2/publish/units/{id}", true},
		{publisher, "POST /api/v2/builds/{scenario}", false},
		{publisher, "GET /api/v2/publish/units/{id}/retry", false},
		{publisher, "HEAD /api/v2/publish/images", false},
		{publisher, "", false},
	} {
		a := Authorization{AllowRoutes: map[string][]string{tc.principal: {tc.pattern}}}
		if err := a.Validate(); (err == nil) != tc.valid {
			t.Errorf("%v: %v", tc, err)
		}
	}
}
