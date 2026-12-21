package testcaserun_test

import (
	"bytes"
	"context"
	"database/sql/driver"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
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

// These fixtures are the two sanitized incident events. Only the SQL boundary
// is replaced: decoding, Ent INSERT construction and result composition are real.
func TestReportDatabaseFailureIsNotAcknowledged(t *testing.T) {
	for _, name := range []string{"target", "control"} {
		t.Run(name, func(t *testing.T) {
			event := reportFixture(t, name)
			for _, outcome := range []string{"rejected", "outcome-unknown"} {
				t.Run(outcome, func(t *testing.T) {
					driver := &reportSQL{err: errors.New(outcome + ": secret-dsn secret-sql secret-payload"), applied: outcome == "outcome-unknown"}
					h := reportHandler(driver)
					var logs bytes.Buffer
					previous := log.Logger
					log.Logger = zerolog.New(&logs)
					defer func() { log.Logger = previous }()

					result := h.Handle(event)
					if cloudevents.IsACK(result) {
						t.Fatalf("database %s returned ACK: %v", outcome, result)
					}
					if result == nil || !strings.Contains(result.Error(), "insert database records failed") {
						t.Fatalf("missing actionable failure receipt: %v", result)
					}
					if driver.attempts != 1 {
						t.Fatalf("INSERT attempts = %d, want one; unknown outcomes must not be retried", driver.attempts)
					}
					if strings.Contains(result.Error()+logs.String(), "secret-") {
						t.Fatalf("SQL failure details leaked: receipt=%v logs=%s", result, &logs)
					}
					var entry map[string]any
					if err := json.Unmarshal(logs.Bytes(), &entry); err != nil {
						t.Fatalf("missing structured event failure log: %v; logs=%s", err, &logs)
					}
					if entry["ce-id"] != event.ID() || entry["ce-type"] != event.Type() {
						t.Fatalf("failure log lacks event correlation: %v", entry)
					}
					if driver.applied && driver.rows != 1 {
						t.Fatalf("unknown-outcome simulation did not apply its one INSERT: rows=%d", driver.rows)
					}
				})
			}
		})
	}
}

func TestReportDatabaseSuccessIsAcknowledged(t *testing.T) {
	for _, name := range []string{"target", "control"} {
		t.Run(name, func(t *testing.T) {
			driver := &reportSQL{applied: true}
			if result := reportHandler(driver).Handle(reportFixture(t, name)); !cloudevents.IsACK(result) {
				t.Fatalf("successful INSERT returned failure: %v", result)
			}
			if driver.attempts != 1 || driver.rows != 1 {
				t.Fatalf("INSERT attempts=%d rows=%d, want one each", driver.attempts, driver.rows)
			}
		})
	}
}

func TestReportInvalidDataIsRedactedAndNotInserted(t *testing.T) {
	event := reportFixture(t, "target")
	if err := event.SetData(cloudevents.ApplicationJSON, []byte(`{"suite":{"long_time":{"case":"secret-payload"}}}`)); err != nil {
		t.Fatal(err)
	}
	driver := &reportSQL{}
	var logs bytes.Buffer
	previous := log.Logger
	log.Logger = zerolog.New(&logs)
	defer func() { log.Logger = previous }()
	result := reportHandler(driver).Handle(event)
	if cloudevents.IsACK(result) || result == nil || strings.Contains(result.Error()+logs.String(), "secret-payload") {
		t.Fatalf("invalid data must produce a redacted failure: receipt=%v logs=%s", result, &logs)
	}
	var entry map[string]any
	if err := json.Unmarshal(logs.Bytes(), &entry); err != nil || entry["ce-id"] != event.ID() || entry["ce-type"] != event.Type() {
		t.Fatalf("invalid data lacks structured event correlation: %s (error=%v)", &logs, err)
	}
	if driver.attempts != 0 {
		t.Fatalf("invalid data attempted %d INSERTs", driver.attempts)
	}
}

func TestReportRetriesOnlyKnownUnwrittenFailures(t *testing.T) {
	deadlock := &mysql.MySQLError{Number: 1213, Message: "secret-deadlock"}
	for _, tc := range []struct {
		name     string
		errors   []error
		attempts int
		elapsed  time.Duration
		ack      bool
	}{
		{"deadlock-recovers", []error{deadlock, nil}, 2, time.Second, true},
		{"bad-connection-recovers", []error{fmt.Errorf("wrapped: %w", driver.ErrBadConn), nil}, 2, time.Second, true},
		{"fourth-attempt-recovers", []error{deadlock, deadlock, deadlock, nil}, 4, 9 * time.Second, true},
		{"exhausted", []error{deadlock, deadlock, deadlock, deadlock}, 4, 9 * time.Second, false},
		{"eof", []error{io.EOF}, 1, 0, false},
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
				var starts []time.Time
				driver := &reportSQL{applied: true}
				driver.exec = func(ctx context.Context) error {
					starts = append(starts, time.Now())
					deadline, ok := ctx.Deadline()
					if !ok || time.Until(deadline) > 10*time.Second {
						t.Error("INSERT must have an at-most 10-second deadline")
					}
					i := driver.attempts - 1
					if i >= len(tc.errors) {
						t.Fatal("unexpected extra INSERT")
					}
					return tc.errors[i]
				}
				start := time.Now()
				result := reportHandler(driver).Handle(reportFixture(t, "target"))
				if cloudevents.IsACK(result) != tc.ack || driver.attempts != tc.attempts || time.Since(start) != tc.elapsed {
					t.Fatalf("ACK=%t attempts=%d elapsed=%s; want %t/%d/%s", cloudevents.IsACK(result), driver.attempts, time.Since(start), tc.ack, tc.attempts, tc.elapsed)
				}
				for i, delay := range []time.Duration{time.Second, 3 * time.Second, 5 * time.Second} {
					if i+1 < len(starts) && starts[i+1].Sub(starts[i]) != delay {
						t.Fatalf("retry %d did not wait %s", i+1, delay)
					}
				}
			})
		})
	}
}

func TestReportWriteHasBoundedDeadline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		driver := &reportSQL{exec: func(ctx context.Context) error {
			// Guard the pre-fix test from hanging when no deadline exists.
			if _, ok := ctx.Deadline(); !ok {
				t.Error("missing write deadline")
				return context.DeadlineExceeded
			}
			<-ctx.Done()
			return ctx.Err()
		}}
		start := time.Now()
		result := reportHandler(driver).Handle(reportFixture(t, "target"))
		if cloudevents.IsACK(result) || driver.attempts != 1 || time.Since(start) != 10*time.Second {
			t.Fatalf("timed-out write must not be retried: ACK=%t attempts=%d elapsed=%s", cloudevents.IsACK(result), driver.attempts, time.Since(start))
		}
	})
}

func TestReportAttemptTimeoutDoesNotRetryEvenWithDeadlockError(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		driver := &reportSQL{exec: func(ctx context.Context) error {
			<-ctx.Done()
			return &mysql.MySQLError{Number: 1213}
		}}
		start := time.Now()
		result := reportHandler(driver).Handle(reportFixture(t, "target"))
		if cloudevents.IsACK(result) || driver.attempts != 1 || time.Since(start) != 10*time.Second {
			t.Fatalf("expired attempt was retried: attempts=%d elapsed=%s", driver.attempts, time.Since(start))
		}
	})
}

func TestReportCancellationReachesDatabaseAndRetryWait(t *testing.T) {
	for _, mode := range []string{"before-write", "during-write", "during-backoff", "second-write"} {
		t.Run(mode, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				wantAttempts := 1
				wantElapsed := 500 * time.Millisecond
				if mode == "before-write" {
					cancel()
					wantAttempts, wantElapsed = 0, 0
				} else if mode == "second-write" {
					wantAttempts, wantElapsed = 2, 1500*time.Millisecond
					time.AfterFunc(wantElapsed, cancel)
				} else {
					time.AfterFunc(wantElapsed, cancel)
				}
				driver := &reportSQL{}
				driver.exec = func(ctx context.Context) error {
					if mode == "during-backoff" || mode == "second-write" && driver.attempts == 1 {
						return &mysql.MySQLError{Number: 1213}
					}
					// Fail fast on a broken context-forwarding implementation.
					if _, ok := ctx.Deadline(); !ok {
						t.Error("database context not bounded")
						return context.Canceled
					}
					<-ctx.Done()
					return ctx.Err()
				}
				h := reportHandler(driver).(interface {
					HandleContext(context.Context, cloudevents.Event) cloudevents.Result
				})
				start := time.Now()
				result := h.HandleContext(ctx, reportFixture(t, "target"))
				if cloudevents.IsACK(result) || driver.attempts != wantAttempts || time.Since(start) != wantElapsed {
					t.Fatalf("cancellation ACK=%t attempts=%d elapsed=%s; want false/%d/%s", cloudevents.IsACK(result), driver.attempts, time.Since(start), wantAttempts, wantElapsed)
				}
			})
		})
	}
}

func TestReportPanicDoesNotRetryOrLeak(t *testing.T) {
	driver := &reportSQL{exec: func(context.Context) error { panic("secret-panic-sql") }}
	var logs bytes.Buffer
	previous := log.Logger
	log.Logger = zerolog.New(&logs)
	defer func() { log.Logger = previous }()
	result := reportHandler(driver).Handle(reportFixture(t, "target"))
	if cloudevents.IsACK(result) || driver.attempts != 1 || strings.Contains(result.Error()+logs.String(), "secret-") {
		t.Fatalf("unsafe panic result: attempts=%d receipt=%v logs=%s", driver.attempts, result, &logs)
	}
}

func TestReportRepeatedDeliveryDoesNotClaimDeduplication(t *testing.T) {
	driver := &reportSQL{applied: true}
	h := reportHandler(driver)
	event := reportFixture(t, "target")
	for range 2 {
		if result := h.Handle(event); !cloudevents.IsACK(result) {
			t.Fatalf("repeat failed: %v", result)
		}
	}
	// The approved design adds no persistent idempotency key. Cross-delivery
	// duplicates remain possible even though unknown writes are not retried.
	if driver.attempts != 2 || driver.rows != 2 {
		t.Fatalf("unexpected hidden deduplication: attempts=%d rows=%d", driver.attempts, driver.rows)
	}
}

func reportHandler(driver *reportSQL) handler.EventHandler {
	client := ent.NewClient(ent.Driver(driver))
	return (&handler.CompositeEventHandler{}).AddHandlers(&testcaserun.Handler{Storage: client.ProblemCaseRun})
}

func reportFixture(t *testing.T, name string) cloudevents.Event {
	t.Helper()
	data, err := os.ReadFile("testdata/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	var event cloudevents.Event
	if err := event.UnmarshalJSON(data); err != nil {
		t.Fatal(err)
	}
	return event
}

type reportSQL struct {
	exec     func(context.Context) error
	err      error
	applied  bool
	attempts int
	rows     int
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
	if d.applied {
		d.rows++
	}
	if d.err != nil {
		return d.err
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
