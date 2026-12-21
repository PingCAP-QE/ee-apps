package handler

import (
	"bytes"
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/rs/zerolog"
	"github.com/rs/zerolog/log"
	"github.com/segmentio/kafka-go"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/config"
	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/events/custom/testcaserun"
)

func TestTestCaseConsumerFailureIsBoundedAndContinues(t *testing.T) {
	for _, mode := range []string{"handler-failure", "panic", "direct-panic", "dead-letter-failure", "dead-letter-timeout"} {
		t.Run(mode, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				var logs bytes.Buffer
				previous := log.Logger
				log.Logger = zerolog.New(&logs)
				defer func() { log.Logger = previous }()
				reader := &testEventReader{cancel: cancel, messages: []kafka.Message{consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 10), consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 11)}}
				legacy := &testEventWriter{}
				fault := &testEventWriter{write: func(ctx context.Context) error {
					if deadline, ok := ctx.Deadline(); !ok || time.Until(deadline) > 10*time.Second {
						t.Error("dead-letter attempt must be bounded to 10 seconds")
						return errors.New("secret-unbounded")
					}
					if mode == "dead-letter-timeout" {
						<-ctx.Done()
						return ctx.Err()
					}
					if mode == "dead-letter-failure" {
						return errors.New("secret-kafka-credentials")
					}
					return nil
				}}
				h := &testConsumerHandler{handle: func(_ context.Context, call int) cloudevents.Result {
					if call == 2 {
						return cloudevents.ResultACK
					}
					if mode == "panic" || mode == "direct-panic" {
						panic("secret-panic-payload")
					}
					return cloudevents.NewReceipt(false, "secret-handler-payload")
				}}
				var eventHandler EventHandler = (&CompositeEventHandler{}).AddHandlers(h)
				if mode == "direct-panic" {
					eventHandler = h
				}
				ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: eventHandler, faultTopic: "existing-dead-letter"}
				start := time.Now()
				var wg sync.WaitGroup
				ec.Start(ctx, &wg)
				wg.Wait()
				if h.calls != 2 || reader.read != 2 || len(fault.messages) != 1 || len(legacy.messages) != 0 {
					t.Fatalf("calls=%d read=%d sync-DLQ=%d legacy-DLQ=%d", h.calls, reader.read, len(fault.messages), len(legacy.messages))
				}
				message := fault.messages[0]
				if message.Topic != "existing-dead-letter" || !bytes.Equal(message.Key, reader.messages[0].Key) || !bytes.Equal(message.Value, reader.messages[0].Value) {
					t.Fatal("dead letter must preserve original key and payload")
				}
				if strings.Contains(logs.String(), "secret-") || !strings.Contains(logs.String(), `"ce-id":"test-event"`) || !strings.Contains(logs.String(), `"ce-type":"test-case-run-report"`) || strings.Count(logs.String(), `"offset":10`) != 1 || !strings.Contains(logs.String(), `"partition":2`) || !strings.Contains(logs.String(), `"topic":"source"`) {
					t.Fatalf("failure log leaked or lost correlation: %s", &logs)
				}
				if strings.HasPrefix(mode, "dead-letter-") && !strings.Contains(logs.String(), "test case dead letter write failed") {
					t.Fatalf("dead-letter loss must be explicit: %s", &logs)
				}
				if mode == "dead-letter-timeout" && time.Since(start) != 10*time.Second {
					t.Fatalf("dead letter blocked for %s", time.Since(start))
				}
			})
		})
	}
}

func TestOtherConsumerEventsKeepLegacyPath(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	reader := &testEventReader{cancel: cancel, messages: []kafka.Message{consumerMessage(t, "other", 20)}}
	legacy, fault := &testEventWriter{}, &testEventWriter{}
	h := &stubHandler{results: []cloudevents.Result{cloudevents.ResultNACK}}
	ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: h, faultTopic: "existing-dead-letter"}
	var wg sync.WaitGroup
	ec.Start(ctx, &wg)
	wg.Wait()
	if reader.read != 1 || len(legacy.messages) != 1 || len(fault.messages) != 0 {
		t.Fatal("other event semantics changed")
	}
}

func TestTestCaseConsumerCancellationReachesHandler(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		time.AfterFunc(500*time.Millisecond, cancel)
		reader := &testEventReader{cancel: cancel, messages: []kafka.Message{consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 30)}}
		h := &testConsumerHandler{handle: func(ctx context.Context, _ int) cloudevents.Result {
			<-ctx.Done()
			return cloudevents.ResultNACK
		}}
		fault := &testEventWriter{write: func(ctx context.Context) error { return ctx.Err() }}
		ec := &EventConsumer{reader: reader, testCaseFaultWriter: fault, handler: (&CompositeEventHandler{}).AddHandlers(h), faultTopic: "existing-dead-letter"}
		start := time.Now()
		var wg sync.WaitGroup
		ec.Start(ctx, &wg)
		wg.Wait()
		if h.calls != 1 || len(fault.messages) != 1 || time.Since(start) != 500*time.Millisecond {
			t.Fatalf("consumer cancellation not propagated: calls=%d DLQ=%d elapsed=%s", h.calls, len(fault.messages), time.Since(start))
		}
	})
}

func TestInvalidEventsAreRedacted(t *testing.T) {
	for _, tc := range []struct {
		name, data, reason string
		deadLetters        int
	}{
		{"data", `{"specversion":"1.0","id":"test-event","type":"test-case-run-report","source":"test","data":{"suite":{"long_time":{"case":"secret-invalid-data"}}}}`, "invalid test case report data", 1},
		{"envelope", `{"specversion":"1.0","type":"test-case-run-report","data":"secret-envelope"`, "invalid CloudEvent envelope", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			message := consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 40)
			message.Value = []byte(tc.data)
			reader := &testEventReader{cancel: cancel, messages: []kafka.Message{message}}
			legacy, fault := &testEventWriter{}, &testEventWriter{}
			var logs bytes.Buffer
			previous := log.Logger
			log.Logger = zerolog.New(&logs)
			defer func() { log.Logger = previous }()
			ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: (&CompositeEventHandler{}).AddHandlers(&testcaserun.Handler{}), faultTopic: "existing-dead-letter"}
			var wg sync.WaitGroup
			ec.Start(ctx, &wg)
			wg.Wait()
			// A bad envelope has no trustworthy type: keep the legacy skip.
			if len(fault.messages) != tc.deadLetters || len(legacy.messages) != 0 || strings.Contains(logs.String(), "secret-") || strings.Contains(logs.String(), "panicked") || !strings.Contains(logs.String(), tc.reason) || !strings.Contains(logs.String(), `"offset":40`) || !strings.Contains(logs.String(), `"topic":"source"`) {
				t.Fatalf("unsafe invalid event handling: DLQ=%d logs=%s", len(fault.messages), &logs)
			}
		})
	}
}

func TestTestCaseFaultWriterSharesConnectionConfiguration(t *testing.T) {
	cfg := config.Kafka{Brokers: []string{"127.0.0.1:1"}}
	legacy := kafka.NewWriter(kafka.WriterConfig{Brokers: cfg.Brokers, Async: true, MaxAttempts: 9})
	ec, err := NewEventConsumer(cfg, "source", &stubHandler{}, legacy)
	if err != nil {
		t.Fatal(err)
	}
	defer ec.Close()
	writer := ec.testCaseFaultWriter.(*kafka.Writer)
	if writer == legacy || writer.Addr != legacy.Addr || writer.Transport != legacy.Transport || writer.Balancer != legacy.Balancer {
		t.Fatal("testcase writer must share only the existing connection configuration")
	}
	if writer.Async || writer.RequiredAcks != kafka.RequireAll || writer.MaxAttempts != 1 || writer.AllowAutoTopicCreation || writer.BatchSize != 1 || writer.WriteTimeout != 5*time.Second || writer.ReadTimeout != 5*time.Second || writer.Logger != nil || writer.ErrorLogger != nil || !legacy.Async || legacy.MaxAttempts != 9 {
		t.Fatalf("unsafe testcase or modified legacy writer: %+v", writer)
	}
}

func consumerMessage(t *testing.T, eventType string, offset int64) kafka.Message {
	t.Helper()
	event := eventOfType(eventType)
	event.SetID("test-event")
	event.SetSource("test")
	value, err := event.MarshalJSON()
	if err != nil {
		t.Fatal(err)
	}
	return kafka.Message{Topic: "source", Partition: 2, Offset: offset, Key: []byte("original-key"), Value: value}
}

type testEventReader struct {
	messages []kafka.Message
	read     int
	cancel   context.CancelFunc
}

func (r *testEventReader) ReadMessage(context.Context) (kafka.Message, error) {
	if r.read == len(r.messages) {
		r.cancel()
		return kafka.Message{}, context.Canceled
	}
	message := r.messages[r.read]
	r.read++
	return message, nil
}
func (*testEventReader) Close() error { return nil }

type testEventWriter struct {
	messages []kafka.Message
	write    func(context.Context) error
}

func (w *testEventWriter) WriteMessages(ctx context.Context, messages ...kafka.Message) error {
	var err error
	if w.write != nil {
		err = w.write(ctx)
	}
	w.messages = append(w.messages, messages...)
	return err
}
func (*testEventWriter) Close() error { return nil }

type testConsumerHandler struct {
	calls  int
	handle func(context.Context, int) cloudevents.Result
}

func (*testConsumerHandler) SupportEventTypes() []string {
	return []string{testcaserun.EventTypeTestCaseRunReport}
}
func (h *testConsumerHandler) Handle(event cloudevents.Event) cloudevents.Result {
	return h.HandleContext(context.Background(), event)
}
func (h *testConsumerHandler) HandleContext(ctx context.Context, _ cloudevents.Event) cloudevents.Result {
	h.calls++
	return h.handle(ctx, h.calls)
}
