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
	for _, mode := range []string{"handler-failure", "panic", "dead-letter-failure", "dead-letter-timeout"} {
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
				fault := &testEventWriter{}
				fault.write = func(ctx context.Context) error {
					deadline, ok := ctx.Deadline()
					if !ok || time.Until(deadline) > 10*time.Second {
						t.Error("dead-letter attempt must be bounded to 10 seconds")
					}
					if mode == "dead-letter-timeout" {
						if !ok {
							return errors.New("secret-unbounded")
						}
						<-ctx.Done()
						return ctx.Err()
					}
					if mode == "dead-letter-failure" {
						return errors.New("secret-kafka-credentials")
					}
					return nil
				}
				h := &testConsumerHandler{handle: func(call int) cloudevents.Result {
					if reader.precommitted != call {
						t.Error("ReadMessage precommit ordering changed")
					}
					if call == 2 {
						return cloudevents.ResultACK
					}
					if mode == "panic" {
						panic("secret-panic-payload")
					}
					return cloudevents.NewReceipt(false, "secret-handler-payload")
				}}
				reader.beforeRead = func(call int) {
					if call == 2 && len(fault.messages) != 1 {
						t.Error("next message read before dead-letter attempt completed")
					}
				}
				ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: (&CompositeEventHandler{}).AddHandlers(h), faultTopic: "existing-dead-letter"}
				start := time.Now()
				var wg sync.WaitGroup
				ec.Start(ctx, &wg)
				wg.Wait()
				if h.calls != 2 || reader.precommitted != 2 || len(fault.messages) != 1 || len(legacy.messages) != 0 {
					t.Fatalf("calls=%d precommitted=%d sync-DLQ=%d legacy-DLQ=%d", h.calls, reader.precommitted, len(fault.messages), len(legacy.messages))
				}
				message := fault.messages[0]
				if message.Topic != "existing-dead-letter" || !bytes.Equal(message.Key, reader.messages[0].Key) || !bytes.Equal(message.Value, reader.messages[0].Value) {
					t.Fatal("dead letter must preserve original key and payload")
				}
				if strings.Contains(logs.String(), "secret-") || !strings.Contains(logs.String(), `"ce-id":"test-event"`) || !strings.Contains(logs.String(), `"offset":10`) || !strings.Contains(logs.String(), `"partition":2`) || !strings.Contains(logs.String(), `"topic":"source"`) {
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
	h := &testConsumerHandler{handle: func(int) cloudevents.Result { return cloudevents.ResultNACK }}
	ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: h, faultTopic: "existing-dead-letter"}
	var wg sync.WaitGroup
	ec.Start(ctx, &wg)
	wg.Wait()
	if reader.precommitted != 1 || h.calls != 1 || len(legacy.messages) != 1 || len(fault.messages) != 0 {
		t.Fatal("other event semantics changed")
	}
}

func TestTestCaseConsumerCancellationReachesHandler(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		time.AfterFunc(500*time.Millisecond, cancel)
		reader := &testEventReader{cancel: cancel, messages: []kafka.Message{consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 30)}}
		h := &testContextConsumerHandler{}
		legacy := &testEventWriter{}
		fault := &testEventWriter{write: func(ctx context.Context) error { return ctx.Err() }}
		ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: (&CompositeEventHandler{}).AddHandlers(h), faultTopic: "existing-dead-letter"}
		start := time.Now()
		var wg sync.WaitGroup
		ec.Start(ctx, &wg)
		wg.Wait()
		if !h.canceled || reader.precommitted != 1 || len(fault.messages) != 1 || time.Since(start) != 500*time.Millisecond {
			t.Fatalf("consumer cancellation not propagated: canceled=%t precommitted=%d DLQ=%d elapsed=%s", h.canceled, reader.precommitted, len(fault.messages), time.Since(start))
		}
	})
}

func TestInvalidTestCaseDataUsesExistingDeadLetter(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	message := consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 40)
	var event cloudevents.Event
	if err := event.UnmarshalJSON(message.Value); err != nil {
		t.Fatal(err)
	}
	if err := event.SetData(cloudevents.ApplicationJSON, []byte(`{"suite":{"long_time":{"case":"secret-invalid-data"}}}`)); err != nil {
		t.Fatal(err)
	}
	var err error
	message.Value, err = event.MarshalJSON()
	if err != nil {
		t.Fatal(err)
	}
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
	if reader.precommitted != 1 || len(fault.messages) != 1 || len(legacy.messages) != 0 || strings.Contains(logs.String(), "secret-") || !strings.Contains(logs.String(), "invalid test case report data") || strings.Contains(logs.String(), "panicked") {
		t.Fatalf("invalid testcase data was not safely dead-lettered: %s", &logs)
	}
}

func TestMalformedEnvelopeLogIsRedactedAndCorrelated(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	message := consumerMessage(t, testcaserun.EventTypeTestCaseRunReport, 50)
	message.Value = []byte(`{"specversion":"1.0","type":"test-case-run-report","data":"secret-envelope"`)
	reader := &testEventReader{cancel: cancel, messages: []kafka.Message{message}}
	legacy, fault := &testEventWriter{}, &testEventWriter{}
	h := &testConsumerHandler{handle: func(int) cloudevents.Result {
		t.Error("malformed envelope reached handler")
		return cloudevents.ResultNACK
	}}
	var logs bytes.Buffer
	previous := log.Logger
	log.Logger = zerolog.New(&logs)
	defer func() { log.Logger = previous }()
	ec := &EventConsumer{reader: reader, writer: legacy, testCaseFaultWriter: fault, handler: h}
	var wg sync.WaitGroup
	ec.Start(ctx, &wg)
	wg.Wait()
	// No trustworthy event type exists after envelope decoding fails. Preserve
	// the old skip behavior, but never expose the raw envelope in error logs.
	if h.calls != 0 || len(fault.messages) != 0 || strings.Contains(logs.String(), "secret-") || !strings.Contains(logs.String(), `"offset":50`) || !strings.Contains(logs.String(), `"topic":"source"`) {
		t.Fatalf("unsafe malformed-envelope log: %s", &logs)
	}
}

func TestTestCaseFaultWriterConfiguration(t *testing.T) {
	writer, err := newTestCaseFaultWriter(config.Kafka{Brokers: []string{"unused.invalid:9092"}})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if writer.Async || writer.RequiredAcks != kafka.RequireAll || writer.MaxAttempts != 1 || writer.AllowAutoTopicCreation || writer.BatchSize != 1 || writer.WriteTimeout > 10*time.Second || writer.ReadTimeout > 10*time.Second {
		t.Fatalf("unbounded or asynchronous testcase dead-letter writer: %+v", writer)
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
	messages     []kafka.Message
	precommitted int
	cancel       context.CancelFunc
	beforeRead   func(int)
}

func (r *testEventReader) ReadMessage(context.Context) (kafka.Message, error) {
	if r.beforeRead != nil {
		r.beforeRead(r.precommitted + 1)
	}
	if r.precommitted == len(r.messages) {
		r.cancel()
		return kafka.Message{}, context.Canceled
	}
	message := r.messages[r.precommitted]
	r.precommitted++ // Model the existing kafka-go ReadMessage precommit.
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

type testContextConsumerHandler struct{ canceled bool }

func (*testContextConsumerHandler) SupportEventTypes() []string {
	return []string{testcaserun.EventTypeTestCaseRunReport}
}
func (*testContextConsumerHandler) Handle(cloudevents.Event) cloudevents.Result {
	panic("context was not forwarded")
}
func (h *testContextConsumerHandler) HandleContext(ctx context.Context, _ cloudevents.Event) cloudevents.Result {
	<-ctx.Done()
	h.canceled = true
	return cloudevents.ResultNACK
}

type testConsumerHandler struct {
	calls  int
	handle func(int) cloudevents.Result
}

func (*testConsumerHandler) SupportEventTypes() []string {
	return []string{testcaserun.EventTypeTestCaseRunReport}
}
func (h *testConsumerHandler) Handle(cloudevents.Event) cloudevents.Result {
	h.calls++
	return h.handle(h.calls)
}
