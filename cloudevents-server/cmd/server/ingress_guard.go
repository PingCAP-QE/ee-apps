package main

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"sync"

	"github.com/gin-gonic/gin"
	"github.com/rs/zerolog/log"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/config"
)

// hubSignature256Header carries the GitHub-compatible body signature. The same
// scheme is already used for tibuild -> Tekton EventListener, so one shared
// vocabulary covers both hops.
const (
	hubSignature256Header = "X-Hub-Signature-256"
	hubSignature256Prefix = "sha256="
)

// unsignedIngressWarnOnce keeps the rollout-mode warning to one line per
// process instead of one per rejected request.
var unsignedIngressWarnOnce sync.Once

// newEventsIngressGuard authenticates and bounds `POST /events` before it
// reaches the CloudEvents handler, which writes to TiDB, Kafka and Lark.
//
// Requests are accepted only when the body carries a valid HMAC-SHA256
// signature from the configured shared secret. The body is read once under a
// size cap, verified, and then restored for the handler.
func newEventsIngressGuard(cfg config.EventsIngress) gin.HandlerFunc {
	secret := []byte(cfg.SignatureKey)
	maxBytes := cfg.EffectiveMaxBodyBytes()

	return func(c *gin.Context) {
		if len(secret) == 0 {
			// config.Validate refuses this outside a deliberate rollout window.
			unsignedIngressWarnOnce.Do(func() {
				log.Warn().
					Str("config_key", "events.allow_unauthenticated").
					Msg("events ingress accepts UNSIGNED requests: any pod in the cluster can forge events")
			})
		}

		body, ok := readLimitedBody(c, maxBytes)
		if !ok {
			return
		}

		if len(secret) > 0 && !verifyHubSignature(secret, body, c.GetHeader(hubSignature256Header)) {
			// Say nothing about which check failed; the sender may be hostile.
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"error": "unauthorized"})
			return
		}

		// Hand the verified bytes to the CloudEvents handler unchanged.
		c.Request.Body = io.NopCloser(bytes.NewReader(body))
		c.Request.ContentLength = int64(len(body))
		c.Next()
	}
}

// readLimitedBody reads the request body under maxBytes and restores nothing:
// on failure it has already answered the request and reports ok=false.
func readLimitedBody(c *gin.Context, maxBytes int64) ([]byte, bool) {
	if c.Request.Body == nil {
		return nil, true
	}

	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, maxBytes)
	body, err := io.ReadAll(c.Request.Body)
	if err != nil {
		status := http.StatusBadRequest
		if _, ok := err.(*http.MaxBytesError); ok {
			status = http.StatusRequestEntityTooLarge
		}
		c.AbortWithStatusJSON(status, gin.H{"error": "invalid body"})
		return nil, false
	}

	return body, true
}

// verifyHubSignature reports whether header is the `sha256=<hex>` HMAC of body
// under secret, compared in constant time.
func verifyHubSignature(secret, body []byte, header string) bool {
	if len(header) != len(hubSignature256Prefix)+sha256.Size*2 {
		return false
	}
	if header[:len(hubSignature256Prefix)] != hubSignature256Prefix {
		return false
	}

	got, err := hex.DecodeString(header[len(hubSignature256Prefix):])
	if err != nil {
		return false
	}

	mac := hmac.New(sha256.New, secret)
	// hash.Hash.Write never returns an error.
	_, _ = mac.Write(body)
	return hmac.Equal(mac.Sum(nil), got)
}
