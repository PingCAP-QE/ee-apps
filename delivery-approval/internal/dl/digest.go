package dl

import "strings"

const sha256DigestPrefix = "sha256:"

// SHA256Hex normalizes an OCI blob digest to the lowercase 64-character hex
// string a user compares with `sha256sum`. It accepts the canonical
// "sha256:<hex>" form and a bare hex string, and rejects any other algorithm so
// a sha512: or unknown digest can never be presented as a sha256 checksum.
func SHA256Hex(digest string) (string, bool) {
	d := strings.TrimSpace(digest)
	if alg, rest, found := strings.Cut(d, ":"); found {
		if !strings.EqualFold(alg, "sha256") {
			return "", false
		}
		d = rest
	}
	if len(d) != 64 {
		return "", false
	}
	hex := strings.ToLower(d)
	for i := 0; i < len(hex); i++ {
		c := hex[i]
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return "", false
		}
	}
	return hex, true
}

// BlobSHA256 returns the pinned blob digest as lowercase hex. It reports false
// when the response carried no artifact or no usable sha256 digest, so callers
// can omit the checksum instead of failing a delivery.
func (s *Share) BlobSHA256() (string, bool) {
	if s == nil || s.Artifact == nil {
		return "", false
	}
	return SHA256Hex(s.Artifact.BlobDigest)
}
