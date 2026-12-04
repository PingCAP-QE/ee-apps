package dl

import "testing"

const validHex = "3b1f4d00000000000000000000000000000000000000000000000000000000ff"

func TestSHA256Hex(t *testing.T) {
	tests := []struct {
		name   string
		digest string
		want   string
		ok     bool
	}{
		{"prefixed", "sha256:" + validHex, validHex, true},
		{"bare", validHex, validHex, true},
		{"uppercase", "sha256:" + "3B1F4D00000000000000000000000000000000000000000000000000000000FF", validHex, true},
		{"padded", "  sha256:" + validHex + "\n", validHex, true},
		{"other algorithm", "sha512:" + validHex, "", false},
		{"too short", "sha256:abc", "", false},
		{"too long", "sha256:" + validHex + "00", "", false},
		{"non-hex", "sha256:" + "zz" + validHex[2:], "", false},
		{"empty", "", "", false},
		{"prefix only", "sha256:", "", false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got, ok := SHA256Hex(tt.digest)
			if got != tt.want || ok != tt.ok {
				t.Fatalf("SHA256Hex(%q) = %q, %v; want %q, %v", tt.digest, got, ok, tt.want, tt.ok)
			}
		})
	}
}
