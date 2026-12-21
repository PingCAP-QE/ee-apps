package testcaserun_test

import (
	"bytes"
	"context"
	"database/sql/driver"
	"errors"
	"fmt"
	"io"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"entgo.io/ent/dialect"
	"entgo.io/ent/dialect/sql"
	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/go-sql-driver/mysql"
	"github.com/rs/zerolog"
	"github.com/rs/zerolog/log"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/ent"
	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/events/custom/testcaserun"
	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/events/handler"
)

// Only SQL execution is replaced; event decoding, Ent builders and the
// production composite handler remain real.
func TestReportWriteResultsAndRetries(t *testing.T) {
	deadlock := &mysql.MySQLError{Number: 1213, Message: "secret-deadlock"}
	for _, tc := range []struct {
		name     string
		errors   []error
		attempts int
		elapsed  time.Duration
		ack      bool
	}{
		{"success", []error{nil}, 1, 0, true},
		{"rejected", []error{errors.New("secret-dsn secret-sql secret-payload")}, 1, 0, false},
		{"deadlock-recovers", []error{fmt.Errorf("wrapped: %w", deadlock), nil}, 2, time.Second, true},
		{"bad-connection-recovers", []error{fmt.Errorf("wrapped: %w", driver.ErrBadConn), nil}, 2, time.Second, true},
		{"fourth-attempt-recovers", []error{deadlock, deadlock, deadlock, nil}, 4, 9 * time.Second, true},
		{"exhausted", []error{deadlock, deadlock, deadlock, deadlock}, 4, 9 * time.Second, false},
		{"eof-unknown-outcome", []error{io.EOF}, 1, 0, false},
		{"unexpected-eof", []error{io.ErrUnexpectedEOF}, 1, 0, false},
		{"deadline", []error{context.DeadlineExceeded}, 1, 0, false},
		{"canceled", []error{context.Canceled}, 1, 0, false},
		{"lock-timeout", []error{&mysql.MySQLError{Number: 1205}}, 1, 0, false},
		{"duplicate-key", []error{&mysql.MySQLError{Number: 1062}}, 1, 0, false},
		{"lost-connection", []error{&mysql.MySQLError{Number: 2013}}, 1, 0, false},
		{"string-matching-forbidden", []error{errors.New("deadlock 1213 bad connection")}, 1, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				var logs bytes.Buffer
				previous := log.Logger
				log.Logger = zerolog.New(&logs)
				defer func() { log.Logger = previous }()
				var starts []time.Time
				db := &reportSQL{}
				db.exec = func(ctx context.Context) error {
					starts = append(starts, time.Now())
					if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) > 10*time.Second {
						t.Error("INSERT must have an at-most 10-second deadline")
					}
					if db.attempts > len(tc.errors) {
						t.Fatal("unexpected extra INSERT")
					}
					return tc.errors[db.attempts-1]
				}
				start := time.Now()
				result := reportHandler(db).Handle(reportEvent(t))
				if cloudevents.IsACK(result) != tc.ack || db.attempts != tc.attempts || time.Since(start) != tc.elapsed {
					t.Fatalf("ACK=%t attempts=%d elapsed=%s; want %t/%d/%s", cloudevents.IsACK(result), db.attempts, time.Since(start), tc.ack, tc.attempts, tc.elapsed)
				}
				for i, delay := range []time.Duration{time.Second, 3 * time.Second, 5 * time.Second} {
					if i+1 < len(starts) && starts[i+1].Sub(starts[i]) != delay {
						t.Fatalf("retry %d did not wait %s", i+1, delay)
					}
				}
				if strings.Contains(fmt.Sprint(result)+logs.String(), "secret-") {
					t.Fatalf("SQL details leaked: receipt=%v logs=%s", result, &logs)
				}
				if !tc.ack && (!strings.Contains(logs.String(), `"ce-id":"test-report"`) || !strings.Contains(logs.String(), `"ce-type":"test-case-run-report"`) || !strings.Contains(fmt.Sprint(result), "insert database records failed")) {
					t.Fatalf("failure lost its safe reason or event correlation: receipt=%v logs=%s", result, &logs)
				}
			})
		})
	}
}

func TestReportWriteTimeoutDoesNotRetry(t *testing.T) {
	for _, err := range []error{context.DeadlineExceeded, &mysql.MySQLError{Number: 1213}} {
		t.Run(err.Error(), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				db := &reportSQL{exec: func(ctx context.Context) error {
					if _, ok := ctx.Deadline(); !ok {
						t.Error("missing write deadline")
						return context.DeadlineExceeded
					}
					<-ctx.Done()
					return err
				}}
				start := time.Now()
				result := reportHandler(db).Handle(reportEvent(t))
				if cloudevents.IsACK(result) || db.attempts != 1 || time.Since(start) != 10*time.Second {
					t.Fatalf("expired attempt was retried: ACK=%t attempts=%d elapsed=%s", cloudevents.IsACK(result), db.attempts, time.Since(start))
				}
			})
		})
	}
}

func TestReportCancellationReachesDatabaseAndRetryWait(t *testing.T) {
	for _, tc := range []struct {
		name       string
		cancelAt   time.Duration
		attempts   int
		firstFails bool
	}{
		{"before-write", 0, 0, false},
		{"during-write", 500 * time.Millisecond, 1, false},
		{"during-backoff", 500 * time.Millisecond, 1, true},
		{"second-write", 1500 * time.Millisecond, 2, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				if tc.cancelAt == 0 {
					cancel()
				} else {
					time.AfterFunc(tc.cancelAt, cancel)
				}
				db := &reportSQL{}
				db.exec = func(ctx context.Context) error {
					if tc.firstFails && db.attempts == 1 {
						return &mysql.MySQLError{Number: 1213}
					}
					if _, ok := ctx.Deadline(); !ok {
						t.Error("database context not bounded")
						return context.Canceled
					}
					<-ctx.Done()
					return ctx.Err()
				}
				start := time.Now()
				result := reportHandler(db).HandleContext(ctx, reportEvent(t))
				if cloudevents.IsACK(result) || db.attempts != tc.attempts || time.Since(start) != tc.cancelAt {
					t.Fatalf("cancellation ACK=%t attempts=%d elapsed=%s; want false/%d/%s", cloudevents.IsACK(result), db.attempts, time.Since(start), tc.attempts, tc.cancelAt)
				}
			})
		})
	}
}

func TestReportPanicDoesNotRetryOrLeak(t *testing.T) {
	db := &reportSQL{exec: func(context.Context) error { panic("secret-panic-sql") }}
	var logs bytes.Buffer
	previous := log.Logger
	log.Logger = zerolog.New(&logs)
	defer func() { log.Logger = previous }()
	result := reportHandler(db).Handle(reportEvent(t))
	if cloudevents.IsACK(result) || db.attempts != 1 || strings.Contains(fmt.Sprint(result)+logs.String(), "secret-") {
		t.Fatalf("unsafe panic result: attempts=%d receipt=%v logs=%s", db.attempts, result, &logs)
	}
}

func reportHandler(db *reportSQL) *handler.CompositeEventHandler {
	client := ent.NewClient(ent.Driver(db))
	return (&handler.CompositeEventHandler{}).AddHandlers(&testcaserun.Handler{Storage: client.ProblemCaseRun})
}

func reportEvent(t *testing.T) cloudevents.Event {
	t.Helper()
	event := cloudevents.NewEvent()
	event.SetID("test-report")
	event.SetType(testcaserun.EventTypeTestCaseRunReport)
	event.SetSource("test")
	event.SetExtension("repo", "org/repo")
	event.SetExtension("branch", "main")
	event.SetExtension("buildurl", "https://ci.invalid/build/1")
	if err := event.SetData(cloudevents.ApplicationJSON, []byte(`{"suite":{"new_flaky":[{"name":"case","reason":"test"}]}}`)); err != nil {
		t.Fatal(err)
	}
	return event
}

type reportSQL struct {
	exec     func(context.Context) error
	attempts int
}

func (d *reportSQL) Exec(ctx context.Context, query string, _, result any) error {
	if !strings.HasPrefix(query, "INSERT INTO `problem_case_runs`") {
		panic("unexpected non-report INSERT: " + query)
	}
	d.attempts++
	if d.exec != nil {
		if err := d.exec(ctx); err != nil {
			return err
		}
	}
	if result != nil {
		*result.(*sql.Result) = reportResult{}
	}
	return nil
}

func (*reportSQL) Query(context.Context, string, any, any) error { panic("unexpected SELECT") }
func (d *reportSQL) Tx(context.Context) (dialect.Tx, error)      { return dialect.NopTx(d), nil }
func (*reportSQL) Close() error                                  { return nil }
func (*reportSQL) Dialect() string                               { return dialect.MySQL }

type reportResult struct{}

func (reportResult) LastInsertId() (int64, error) { return 1, nil }
func (reportResult) RowsAffected() (int64, error) { return 1, nil }
