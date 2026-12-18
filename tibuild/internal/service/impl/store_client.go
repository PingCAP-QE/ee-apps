package impl

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"strings"
	"time"

	entgo "entgo.io/ent"
	"entgo.io/ent/dialect"
	entsql "entgo.io/ent/dialect/sql"
	"github.com/go-sql-driver/mysql"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

const (
	storeDialTimeout        = 3 * time.Second
	storeWriteTimeout       = 5 * time.Second
	storeOperationTimeout   = 8 * time.Second
	storeReadAttemptTimeout = 3 * time.Second
	storeReadAttempts       = 2
)

func newStoreClient(cfg config.Store) (*ent.Client, error) {
	var drv *entsql.Driver
	if cfg.Driver == dialect.MySQL {
		pool, err := cfg.PoolSettings()
		if err != nil {
			return nil, err
		}
		connector, err := mysqlStoreConnector(cfg.DSN)
		if err != nil {
			return nil, fmt.Errorf("open mysql store: %w", err)
		}
		db := sql.OpenDB(connector)
		db.SetMaxOpenConns(pool.MaxOpenConns)
		db.SetMaxIdleConns(pool.MaxIdleConns)
		db.SetConnMaxLifetime(pool.ConnMaxLifetime)
		db.SetConnMaxIdleTime(pool.ConnMaxIdleTime)
		drv = entsql.OpenDB(cfg.Driver, db)
	} else {
		var err error
		drv, err = entsql.Open(cfg.Driver, cfg.DSN)
		if err != nil {
			return nil, fmt.Errorf("open store: %w", err)
		}
	}

	// Schema migration uses the socket limits and its own retry policy.
	var schemaDriver dialect.Driver = drv
	if cfg.Driver == dialect.MySQL {
		schemaDriver = &mysqlSchemaDriver{Driver: drv}
	}
	client := ent.NewClient(ent.Driver(schemaDriver))
	if err := createSchema(context.Background(), client); err != nil {
		_ = client.Close()
		return nil, err
	}
	if cfg.Driver == dialect.MySQL {
		client = ent.NewClient(ent.Driver(&storeDriver{
			Driver:           drv,
			operationTimeout: storeOperationTimeout,
			readTimeout:      storeReadAttemptTimeout,
		}))
	}
	return client, nil
}

// mysqlStoreConnector keeps explicit positive DSN timeouts and TLS
// settings. The defaults bound handshake, statement I/O and COMMIT reads.
func mysqlStoreConnector(dsn string) (driver.Connector, error) {
	cfg, err := mysql.ParseDSN(dsn)
	if err != nil {
		return nil, err
	}
	if cfg.Timeout <= 0 {
		cfg.Timeout = storeDialTimeout
	}
	if cfg.ReadTimeout <= 0 {
		cfg.ReadTimeout = storeOperationTimeout
	}
	if cfg.WriteTimeout <= 0 {
		cfg.WriteTimeout = storeWriteTimeout
	}
	return mysql.NewConnector(cfg)
}

// mysqlSchemaDriver wraps only the startup migration client. Atlas inspects
// INFORMATION_SCHEMA before opening the transaction that applies its plan.
// Retry a failed metadata read before any rows escape. Exec and Tx continue
// to use the underlying driver directly.
type mysqlSchemaDriver struct{ dialect.Driver }

func (d *mysqlSchemaDriver) Query(ctx context.Context, query string, args, dest any) error {
	fields := strings.Fields(query)
	if len(fields) == 0 || fields[0] != "SELECT" || !strings.Contains(query, "INFORMATION_SCHEMA.") {
		return d.Driver.Query(ctx, query, args, dest)
	}
	_, err := retryStoreOperation(ctx, storeReadAttempts, isStoreConnectionError, func(ctx context.Context) (struct{}, error) {
		return struct{}{}, d.Driver.Query(ctx, query, args, dest)
	})
	return err
}

type storeDriver struct {
	*entsql.Driver
	operationTimeout time.Duration
	readTimeout      time.Duration
}

func (d *storeDriver) Query(ctx context.Context, query string, args, dest any) error {
	ctx, cancel := context.WithTimeout(ctx, d.operationTimeout)
	attempts, timeout := 1, d.operationTimeout
	// Ent marks its read builders with a query context. Limit replay to
	// top-level SELECTs before handing any rows to the caller.
	if entgo.QueryFromContext(ctx) != nil && strings.HasPrefix(query, "SELECT ") {
		timeout = d.readTimeout
		if ctx.Value(workerReadKey{}) == nil {
			attempts = storeReadAttempts
		}
	}
	_, err := retryStoreOperation(ctx, attempts, isStoreConnectionError, func(ctx context.Context) (struct{}, error) {
		attempt, stopAttempt := context.WithTimeout(ctx, timeout)
		if err := d.Driver.Query(attempt, query, args, dest); err != nil {
			stopAttempt()
			return struct{}{}, err
		}
		wrapStoreRows(dest, func() {
			stopAttempt()
			cancel()
		})
		return struct{}{}, nil
	})
	if err != nil {
		cancel()
	}
	return err
}

func (d *storeDriver) Exec(ctx context.Context, query string, args, dest any) error {
	ctx, cancel := context.WithTimeout(ctx, d.operationTimeout)
	defer cancel()
	return d.Driver.Exec(ctx, query, args, dest)
}

func (d *storeDriver) Tx(ctx context.Context) (dialect.Tx, error) {
	return d.BeginTx(ctx, nil)
}

func (d *storeDriver) BeginTx(ctx context.Context, opts *entsql.TxOptions) (dialect.Tx, error) {
	ctx, cancel := context.WithTimeout(ctx, d.operationTimeout)
	tx, err := d.Driver.BeginTx(ctx, opts)
	if err != nil {
		cancel()
		return nil, err
	}
	return &storeTx{Tx: tx, ctx: ctx, cancel: cancel}, nil
}

type storeTx struct {
	dialect.Tx
	ctx    context.Context
	cancel context.CancelFunc
}

func (tx *storeTx) Query(ctx context.Context, query string, args, dest any) error {
	deadline, _ := tx.ctx.Deadline()
	ctx, cancel := context.WithDeadline(ctx, deadline)
	if err := tx.Tx.Query(ctx, query, args, dest); err != nil {
		cancel()
		return err
	}
	wrapStoreRows(dest, cancel)
	return nil
}

func (tx *storeTx) Exec(ctx context.Context, query string, args, dest any) error {
	deadline, _ := tx.ctx.Deadline()
	ctx, cancel := context.WithDeadline(ctx, deadline)
	defer cancel()
	return tx.Tx.Exec(ctx, query, args, dest)
}

func (tx *storeTx) Commit() error {
	defer tx.cancel()
	err := tx.Tx.Commit()
	if errors.Is(err, sql.ErrTxDone) && tx.ctx.Err() != nil {
		return tx.ctx.Err()
	}
	return err
}

func (tx *storeTx) Rollback() error {
	defer tx.cancel()
	return tx.Tx.Rollback()
}

type storeRows struct {
	entsql.ColumnScanner
	cancel context.CancelFunc
}

func (r storeRows) Close() error {
	defer r.cancel()
	return r.ColumnScanner.Close()
}

func wrapStoreRows(dest any, cancel context.CancelFunc) {
	// The underlying Ent SQL driver only accepts *Rows on a successful query.
	rows := dest.(*entsql.Rows)
	rows.ColumnScanner = storeRows{rows.ColumnScanner, cancel}
}
