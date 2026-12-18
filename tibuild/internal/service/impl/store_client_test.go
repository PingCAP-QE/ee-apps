package impl

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"io"
	"testing"
	"time"

	entgo "entgo.io/ent"
	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/go-sql-driver/mysql"
	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
)

func TestStoreDriverRetriesTopLevelRead(t *testing.T) {
	for _, err := range []error{mysql.ErrInvalidConn, context.DeadlineExceeded, io.EOF} {
		t.Run(err.Error(), func(t *testing.T) {
			attempts := 0
			var queryCtx context.Context
			d := openTestStoreDriver(t, &testStoreConn{
				query: func(ctx context.Context) (driver.Rows, error) {
					attempts++
					if attempts == 1 {
						if err == context.DeadlineExceeded {
							<-ctx.Done()
							return nil, ctx.Err()
						}
						return nil, err
					}
					queryCtx = ctx
					return &testStoreRows{}, nil
				},
			})
			ctx := entgo.NewQueryContext(context.Background(), &entgo.QueryContext{})
			var rows entsql.Rows
			require.NoError(t, d.Query(ctx, "SELECT 1", []any{}, &rows))
			defer rows.Close()
			require.Equal(t, 2, attempts)
			require.NoError(t, queryCtx.Err(), "the read deadline must stay active while the caller scans")
			require.True(t, rows.Next())
			var value int
			require.NoError(t, rows.Scan(&value))
			require.Equal(t, 1, value)
			require.NoError(t, rows.Close())
			require.ErrorIs(t, queryCtx.Err(), context.Canceled)
		})
	}
}

func TestStoreDriverRetriesGeneratedEntRead(t *testing.T) {
	attempts := 0
	d := openTestStoreDriver(t, &testStoreConn{query: func(context.Context) (driver.Rows, error) {
		attempts++
		if attempts == 1 {
			return nil, mysql.ErrInvalidConn
		}
		return &testStoreRows{}, nil
	}})
	count, err := ent.NewClient(ent.Driver(d)).PublishUnit.Query().Count(context.Background())
	require.NoError(t, err)
	require.Equal(t, 1, count)
	require.Equal(t, 2, attempts)
}

func TestStoreDriverDoesNotReplayWritesOrTransactionReads(t *testing.T) {
	var queries, writes int
	d := openTestStoreDriver(t, &testStoreConn{
		query: func(context.Context) (driver.Rows, error) {
			queries++
			return nil, mysql.ErrInvalidConn
		},
		exec: func(context.Context) (driver.Result, error) {
			writes++
			return nil, mysql.ErrInvalidConn
		},
	})
	ctx := entgo.NewQueryContext(context.Background(), &entgo.QueryContext{})
	require.ErrorIs(t, d.Exec(ctx, "UPDATE x SET y=1", []any{}, nil), mysql.ErrInvalidConn)
	require.Equal(t, 1, writes)

	tx, err := d.Tx(ctx)
	require.NoError(t, err)
	defer tx.Rollback()
	var rows entsql.Rows
	require.ErrorIs(t, tx.Query(ctx, "SELECT 1", []any{}, &rows), mysql.ErrInvalidConn)
	require.Equal(t, 1, queries)
}

func TestStoreDriverHonorsParentDeadline(t *testing.T) {
	queries := 0
	d := openTestStoreDriver(t, &testStoreConn{query: func(ctx context.Context) (driver.Rows, error) {
		queries++
		<-ctx.Done()
		return nil, ctx.Err()
	}})

	d.readTimeout = time.Second
	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	ctx = entgo.NewQueryContext(ctx, &entgo.QueryContext{})

	var rows entsql.Rows
	require.ErrorIs(t, d.Query(ctx, "SELECT 1", []any{}, &rows), context.DeadlineExceeded)
	require.Equal(t, 1, queries)
}

func TestStoreDriverDoesNotReplayAfterReturningRows(t *testing.T) {
	queries := 0
	d := openTestStoreDriver(t, &testStoreConn{query: func(context.Context) (driver.Rows, error) {
		queries++
		return &testStoreRows{nextErr: mysql.ErrInvalidConn}, nil
	}})
	ctx := entgo.NewQueryContext(context.Background(), &entgo.QueryContext{})
	var rows entsql.Rows
	require.NoError(t, d.Query(ctx, "SELECT 1", []any{}, &rows))
	defer rows.Close()
	require.False(t, rows.Next())
	require.ErrorIs(t, rows.Err(), mysql.ErrInvalidConn)
	require.Equal(t, 1, queries)
}

func openTestStoreDriver(t *testing.T, conn *testStoreConn) *storeDriver {
	t.Helper()
	db := sql.OpenDB(testStoreConnector{conn: conn})
	t.Cleanup(func() { require.NoError(t, db.Close()) })
	return &storeDriver{
		Driver:           entsql.OpenDB(dialect.MySQL, db),
		operationTimeout: 2 * time.Second,
		readTimeout:      50 * time.Millisecond,
	}
}

type testStoreConnector struct{ conn *testStoreConn }

func (c testStoreConnector) Connect(context.Context) (driver.Conn, error) { return c.conn, nil }
func (c testStoreConnector) Driver() driver.Driver                        { return nil }

type testStoreConn struct {
	query func(context.Context) (driver.Rows, error)
	exec  func(context.Context) (driver.Result, error)
}

func (c *testStoreConn) Prepare(string) (driver.Stmt, error) { return nil, driver.ErrSkip }
func (c *testStoreConn) Begin() (driver.Tx, error)           { return testStoreTx{}, nil }
func (c *testStoreConn) Close() error                        { return nil }

func (c *testStoreConn) QueryContext(ctx context.Context, _ string, _ []driver.NamedValue) (driver.Rows, error) {
	return c.query(ctx)
}

func (c *testStoreConn) ExecContext(ctx context.Context, _ string, _ []driver.NamedValue) (driver.Result, error) {
	return c.exec(ctx)
}

type testStoreTx struct{}

func (testStoreTx) Commit() error   { return nil }
func (testStoreTx) Rollback() error { return nil }

type testStoreRows struct {
	done    bool
	nextErr error
}

func (*testStoreRows) Columns() []string { return []string{"value"} }
func (*testStoreRows) Close() error      { return nil }
func (r *testStoreRows) Next(dest []driver.Value) error {
	if r.nextErr != nil {
		return r.nextErr
	}
	if r.done {
		return io.EOF
	}
	r.done = true
	dest[0] = int64(1)
	return nil
}

func TestWorkerReadSharesRetryBudgetWithDriver(t *testing.T) {
	for _, tc := range []struct {
		name           string
		firstScanError bool
	}{
		{"lost rows", true},
		{"unavailable", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			queries := 0
			d := openTestStoreDriver(t, &testStoreConn{query: func(context.Context) (driver.Rows, error) {
				queries++
				if !tc.firstScanError {
					return nil, mysql.ErrInvalidConn
				}
				if queries == 1 {
					return &testStoreRows{nextErr: mysql.ErrInvalidConn}, nil
				}
				return &testStoreRows{}, nil
			}})
			db := ent.NewClient(ent.Driver(d))
			count, err := retryWorkerRead(context.Background(), func(ctx context.Context) (int, error) {
				return db.PublishUnit.Query().Count(ctx)
			})
			if tc.firstScanError {
				require.NoError(t, err)
				require.Equal(t, 1, count)
				require.Equal(t, 2, queries)
			} else {
				require.ErrorIs(t, err, mysql.ErrInvalidConn)
				require.Equal(t, storeRetryAttempts, queries)
			}
		})
	}
}

func TestWorkerReadRecoversFromConnectionEOF(t *testing.T) {
	queries := 0
	d := openTestStoreDriver(t, &testStoreConn{query: func(context.Context) (driver.Rows, error) {
		queries++
		if queries == 1 {
			return nil, io.EOF
		}
		return &testStoreRows{}, nil
	}})
	db := ent.NewClient(ent.Driver(d))
	count, err := retryWorkerRead(context.Background(), func(ctx context.Context) (int, error) {
		return db.ImageSyncTask.Query().Count(ctx)
	})
	require.NoError(t, err)
	require.Equal(t, 1, count)
	// The second query ends normally with Rows.Next returning io.EOF.
	require.Equal(t, 2, queries)
}

func TestWorkerReadRecoversAfterTimeoutThenLostConnection(t *testing.T) {
	queries := 0
	d := openTestStoreDriver(t, &testStoreConn{query: func(ctx context.Context) (driver.Rows, error) {
		queries++
		switch queries {
		case 1:
			<-ctx.Done()
			return nil, ctx.Err()
		case 2:
			return &testStoreRows{nextErr: mysql.ErrInvalidConn}, nil
		default:
			return &testStoreRows{}, nil
		}
	}})
	db := ent.NewClient(ent.Driver(d))
	count, err := retryWorkerRead(context.Background(), func(ctx context.Context) (int, error) {
		return db.PublishUnit.Query().Count(ctx)
	})
	require.NoError(t, err)
	require.Equal(t, 1, count)
	require.Equal(t, 3, queries)
}

func TestWorkerReadHonorsCancellationBetweenAttempts(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	attempts := 0
	_, err := retryWorkerRead(ctx, func(context.Context) (int, error) {
		attempts++
		if attempts == 2 {
			cancel()
		}
		return 0, mysql.ErrInvalidConn
	})
	require.ErrorIs(t, err, context.Canceled)
	require.Equal(t, 2, attempts)
}

func TestMySQLSchemaDriverRecoversMetadataBeforeReturningRows(t *testing.T) {
	queries := 0
	raw := openTestStoreDriver(t, &testStoreConn{query: func(context.Context) (driver.Rows, error) {
		queries++
		if queries == 1 {
			return nil, mysql.ErrInvalidConn
		}
		return &testStoreRows{}, nil
	}})
	d := &mysqlSchemaDriver{Driver: raw.Driver}
	var rows entsql.Rows
	// Atlas emits a multiline SELECT when inspecting table foreign keys.
	query := "\nSELECT\n t1.TABLE_NAME FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS t1"
	require.NoError(t, d.Query(context.Background(), query, []any{}, &rows))
	defer rows.Close()
	require.True(t, rows.Next())
	require.Equal(t, 2, queries)
}

func TestMySQLSchemaDriverLimitsRetriesToMetadata(t *testing.T) {
	var queries, writes int
	raw := openTestStoreDriver(t, &testStoreConn{
		query: func(context.Context) (driver.Rows, error) {
			queries++
			return nil, mysql.ErrInvalidConn
		},
		exec: func(context.Context) (driver.Result, error) {
			writes++
			return nil, mysql.ErrInvalidConn
		},
	})
	d := &mysqlSchemaDriver{Driver: raw.Driver}
	ctx := context.Background()
	var rows entsql.Rows
	const metadata = "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES"
	require.ErrorIs(t, d.Query(ctx, metadata, []any{}, &rows), mysql.ErrInvalidConn)
	require.Equal(t, 2, queries)
	require.ErrorIs(t, d.Query(ctx, "SELECT 1", []any{}, &rows), mysql.ErrInvalidConn)
	require.Equal(t, 3, queries)
	require.ErrorIs(t, d.Exec(ctx, "CREATE TABLE x (id INT)", []any{}, nil), mysql.ErrInvalidConn)
	require.Equal(t, 1, writes)
	tx, err := d.Tx(ctx)
	require.NoError(t, err)
	defer tx.Rollback()
	require.ErrorIs(t, tx.Query(ctx, metadata, []any{}, &rows), mysql.ErrInvalidConn)
	require.Equal(t, 4, queries)
}

func TestMySQLSchemaDriverReturnsNonConnectionErrors(t *testing.T) {
	failure := &mysql.MySQLError{Number: 1142, Message: "SELECT command denied"}
	queries := 0
	raw := openTestStoreDriver(t, &testStoreConn{query: func(context.Context) (driver.Rows, error) {
		queries++
		return nil, failure
	}})
	d := &mysqlSchemaDriver{Driver: raw.Driver}
	var rows entsql.Rows
	err := d.Query(context.Background(), "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES", []any{}, &rows)
	require.ErrorIs(t, err, failure)
	require.Equal(t, 1, queries)
}
