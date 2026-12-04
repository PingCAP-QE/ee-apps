package impl

import (
	"context"
	"database/sql/driver"
	"errors"
	"strings"
	"time"

	"github.com/go-sql-driver/mysql"
)

const (
	// storeRetryAttempts bounds retries of idempotent store operations that
	// fail because a pooled connection was already closed by the server.
	storeRetryAttempts = 3
	// storeRetryBaseDelay is deliberately longer than a tight loop. The
	// authzd/OpenFGA incident showed that three retries inside 50ms finish
	// before the pool has noticed the broken connection, so all three hit the
	// same dead conn. 250ms/500ms gives the pool time to evict it.
	storeRetryBaseDelay = 250 * time.Millisecond
)

// retryOnBadConn retries fn when it fails on a dead pooled connection.
//
// go-sql-driver returns ErrInvalidConn from packets.go when a read on a
// connection closed by the server fails. ErrInvalidConn is not
// driver.ErrBadConn, so database/sql does not retry automatically and the
// error escapes as an HTTP 500. Only use this for idempotent operations: the
// first attempt may have reached the server before the connection died.
func retryOnBadConn[T any](ctx context.Context, fn func(context.Context) (T, error)) (T, error) {
	var zero T
	var err error
	for attempt := 0; attempt < storeRetryAttempts; attempt++ {
		var value T
		value, err = fn(ctx)
		if err == nil || !isBadConnError(err) {
			return value, err
		}
		if attempt == storeRetryAttempts-1 {
			break
		}
		select {
		case <-ctx.Done():
			return zero, ctx.Err()
		case <-time.After(time.Duration(attempt+1) * storeRetryBaseDelay):
		}
	}
	return zero, err
}

// isBadConnError reports whether err means the pooled connection is stale.
func isBadConnError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, driver.ErrBadConn) || errors.Is(err, mysql.ErrInvalidConn) {
		return true
	}
	// The mysql driver logs "unexpected EOF" from packets.go:58 and wraps it
	// in ErrInvalidConn, but keep the string check for errors wrapped by ent.
	return strings.Contains(err.Error(), "unexpected EOF")
}
