package impl

import (
	"context"
	"database/sql/driver"
	"errors"
	"io"
	"net"
	"strings"
	"time"

	"github.com/go-sql-driver/mysql"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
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
	return retryStoreOperation(ctx, storeRetryAttempts, isBadConnError, fn)
}

type workerReadKey struct{}

// retryWorkerRead retries a complete, read-only lookup, including errors from
// scanning rows. A timed-out attempt can be followed by another stale pooled
// connection. Allow the same three attempts as retryOnBadConn inside one
// operation deadline, with no nested driver retries. Never retry a mutation.
func retryWorkerRead[T any](ctx context.Context, read func(context.Context) (T, error)) (T, error) {
	ctx, cancel := context.WithTimeout(ctx, storeOperationTimeout)
	defer cancel()
	ctx = context.WithValue(ctx, workerReadKey{}, true)
	return retryStoreOperation(ctx, storeRetryAttempts, isStoreConnectionError, read)
}

func retryStoreOperation[T any](ctx context.Context, attempts int, retryable func(error) bool, fn func(context.Context) (T, error)) (T, error) {
	var zero T
	var err error
	for attempt := 0; attempt < attempts; attempt++ {
		if err := ctx.Err(); err != nil {
			return zero, err
		}
		var value T
		value, err = fn(ctx)
		if err == nil || !retryable(err) {
			return value, err
		}
		if attempt == attempts-1 {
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

func isStoreConnectionError(err error) bool {
	var netErr net.Error
	// A peer closing during the MySQL TLS handshake can return plain EOF.
	// database/sql consumes the normal end of rows before this check.
	return isBadConnError(err) || errors.Is(err, io.EOF) || errors.Is(err, context.DeadlineExceeded) ||
		(errors.As(err, &netErr) && netErr.Timeout())
}

// confirmStoreWrite looks up the result by a key reserved before the write.
// If the result is absent or cannot be verified, keep the write error.
func confirmStoreWrite[T any](ctx context.Context, writeErr error, lookup func(context.Context) (T, error)) (T, error) {
	var zero T
	if ctx.Err() != nil {
		return zero, writeErr
	}
	value, err := lookup(ctx)
	if ent.IsNotFound(err) {
		return zero, writeErr
	}
	if err != nil {
		return zero, errors.Join(writeErr, err)
	}
	return value, nil
}

// isBadConnError reports a broken database connection.
func isBadConnError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, driver.ErrBadConn) || errors.Is(err, mysql.ErrInvalidConn) || errors.Is(err, io.ErrUnexpectedEOF) {
		return true
	}
	// The mysql driver logs "unexpected EOF" from packets.go:58 and wraps it
	// in ErrInvalidConn, but keep the string check for errors wrapped by ent.
	return strings.Contains(err.Error(), "unexpected EOF")
}
