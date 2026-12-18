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
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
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

// Interrupt the first completed read, after the SQL driver has returned rows.
// This covers failures the low-level retry before Query returns cannot see.
func loseFirstWorkerRead() ent.Interceptor {
	lost := false
	return ent.InterceptFunc(func(next ent.Querier) ent.Querier {
		return ent.QuerierFunc(func(ctx context.Context, q ent.Query) (ent.Value, error) {
			value, err := next.Query(ctx, q)
			if !lost && err == nil {
				lost = true
				return nil, mysql.ErrInvalidConn
			}
			return value, err
		})
	})
}

func TestWorkerReadsRecoverBeforeClaim(t *testing.T) {
	ctx := context.Background()
	t.Run("image sync", func(t *testing.T) {
		db := serverlessTestDB(t)
		svc := newLeaseTestService(t, db, config.Worker{ID: "worker-a", Targets: []string{"*"}})
		task := createLeaseTestTask(t, db, "docker.io", TaskStatusPending)
		db.ImageSyncTask.Intercept(loseFirstWorkerRead())
		claimed, err := svc.claimOne(ctx)
		require.NoError(t, err)
		require.Equal(t, task.ID, claimed.ID)
		require.Equal(t, 1, claimed.Attempts)
	})
	t.Run("publish", func(t *testing.T) {
		const artifact = "example.com/hub/pingcap/widget/image:v8.5.0-enterprise"
		svc := newPublishWorkerTestService(t, newRegistryStub(map[string]string{artifact: publishTestDigest}), nil)
		unit := enqueue(t, svc, artifact)
		svc.db.PublishStep.Intercept(loseFirstWorkerRead())
		step, err := svc.claimStep(ctx)
		require.NoError(t, err)
		require.Equal(t, unit.Steps[0].ID, step.ID)
		require.Equal(t, 1, step.Attempts)
	})
}

func TestEmptyReaperDoesNotWrite(t *testing.T) {
	db := serverlessTestDB(t)
	svc := newLeaseTestService(t, db, config.Worker{ID: "worker-a"})
	db.ImageSyncTask.Intercept(loseFirstWorkerRead())
	db.ImageSyncTask.Use(func(ent.Mutator) ent.Mutator {
		return ent.MutateFunc(func(context.Context, ent.Mutation) (ent.Value, error) {
			return nil, errors.New("unexpected lease update")
		})
	})
	count, err := svc.reapOnce(context.Background())
	require.NoError(t, err)
	require.Zero(t, count)
}

func TestEmptyPublishQueueSkipsUnitLookup(t *testing.T) {
	svc := newPublishWorkerTestService(t, newRegistryStub(nil), nil)
	svc.db.PublishUnit.Intercept(ent.InterceptFunc(func(ent.Querier) ent.Querier {
		return ent.QuerierFunc(func(context.Context, ent.Query) (ent.Value, error) {
			return nil, errors.New("unexpected publish unit lookup")
		})
	}))
	step, err := svc.claimStep(context.Background())
	require.NoError(t, err)
	require.Nil(t, step)
}
