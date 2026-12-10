package impl

import (
	"context"
	"database/sql/driver"
	"errors"
	"fmt"
	"testing"

	"github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
)

func TestIsBadConnError(t *testing.T) {
	tests := []struct {
		name string
		err  error
		want bool
	}{
		{"nil", nil, false},
		{"driver bad conn", driver.ErrBadConn, true},
		{"mysql invalid conn", mysql.ErrInvalidConn, true},
		{"wrapped invalid conn", fmt.Errorf("upsert: %w", mysql.ErrInvalidConn), true},
		{"unexpected EOF", errors.New("read tcp: unexpected EOF"), true},
		{"real error", errors.New("duplicate key"), false},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			require.Equal(t, tt.want, isBadConnError(tt.err))
		})
	}
}

func TestRetryOnBadConnStopsAfterBudget(t *testing.T) {
	var attempts int
	_, err := retryOnBadConn(context.Background(), func(context.Context) (int, error) {
		attempts++
		return 0, mysql.ErrInvalidConn
	})
	require.ErrorIs(t, err, mysql.ErrInvalidConn)
	require.Equal(t, storeRetryAttempts, attempts)
}

func TestRetryOnBadConnRecoversAndKeepsRealErrors(t *testing.T) {
	t.Run("recovers", func(t *testing.T) {
		var attempts int
		got, err := retryOnBadConn(context.Background(), func(context.Context) (int, error) {
			attempts++
			if attempts < 3 {
				return 0, mysql.ErrInvalidConn
			}
			return 42, nil
		})
		require.NoError(t, err)
		require.Equal(t, 42, got)
		require.Equal(t, 3, attempts)
	})

	t.Run("real error is not retried", func(t *testing.T) {
		realErr := errors.New("constraint failed")
		var attempts int
		_, err := retryOnBadConn(context.Background(), func(context.Context) (int, error) {
			attempts++
			return 0, realErr
		})
		require.ErrorIs(t, err, realErr)
		require.Equal(t, 1, attempts)
	})
}

// loseStoreMutationResponse lets the database apply a worker's guarded update
// before simulating a broken connection on its reply.
func loseStoreMutationResponse(next ent.Mutator) ent.Mutator {
	return ent.MutateFunc(func(ctx context.Context, mutation ent.Mutation) (ent.Value, error) {
		if _, err := next.Mutate(ctx, mutation); err != nil {
			return nil, err
		}
		return nil, mysql.ErrInvalidConn
	})
}
