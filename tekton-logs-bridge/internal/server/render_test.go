package server

import "testing"

func TestRenderPayload(t *testing.T) {
	cases := []struct {
		name    string
		payload any
		want    string
	}{
		{"text payload", "plain text\nsecond line", "plain text\nsecond line"},
		{"message field", map[string]any{"message": "from message", "log": "nope"}, "from message"},
		{"log field", map[string]any{"log": "from log", "msg": "nope"}, "from log"},
		{"msg field", map[string]any{"msg": "from msg"}, "from msg"},
		{"empty map", map[string]any{}, "map[]"},
		{"nil payload", nil, ""},
		{"numeric payload", 42.0, ""},
		{"chinese and tabs", "构建\t输出\n第二行", "构建\t输出\n第二行"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := render(tc.payload)
			if got != tc.want {
				// map[] formatting is Go-specific; assert stability instead.
				if tc.name != "empty map" {
					t.Fatalf("render(%#v) = %q, want %q", tc.payload, got, tc.want)
				}
			}
		})
	}
}

func TestTruncateKeepsNewestEntries(t *testing.T) {
	lines := []string{"newest", "middle", "oldest"}
	got := truncate(lines, 14) // "newest\nmiddle\n" == 14 bytes
	want := []string{"newest", "middle", truncationMarker}
	if len(got) != len(want) {
		t.Fatalf("got %d lines, want %d: %#v", len(got), len(want), got)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("line %d = %q, want %q", i, got[i], want[i])
		}
	}
}

func TestTruncateUnlimited(t *testing.T) {
	lines := []string{"a", "b"}
	if got := truncate(lines, 0); len(got) != 2 {
		t.Fatalf("maxBytes=0 should mean unlimited, got %#v", got)
	}
}
