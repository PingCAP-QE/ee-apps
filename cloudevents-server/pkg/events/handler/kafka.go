package handler

import (
	"context"
	"sync"
	"time"

	cloudevents "github.com/cloudevents/sdk-go/v2"
	"github.com/rs/zerolog/log"
	kafka "github.com/segmentio/kafka-go"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/config"
	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/events/custom/testcaserun"
	skakfa "github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/kafka"
)

func NewEventProducer(cfg config.Kafka) (*EventProducer, error) {
	writer, err := skakfa.NewWriter(cfg.Authentication, cfg.Brokers, "", cfg.ClientID)
	if err != nil {
		return nil, err
	}

	return &EventProducer{
		writer:           writer,
		unknowEventTopic: cfg.Producer.DefaultTopic,
		topicMapping:     cfg.Producer.TopicMapping,
	}, nil
}

func NewEventConsumer(cfg config.Kafka, topic string, hander EventHandler, faultWriter *kafka.Writer) (*EventConsumer, error) {
	reader, err := skakfa.NewReader(cfg.Authentication, cfg.Brokers, topic, cfg.Consumer.GroupID, cfg.ClientID)
	if err != nil {
		return nil, err
	}

	testCaseFaultWriter, err := newTestCaseFaultWriter(cfg)
	if err != nil {
		reader.Close()
		return nil, err
	}

	return &EventConsumer{
		reader:              reader,
		handler:             hander,
		writer:              faultWriter,
		testCaseFaultWriter: testCaseFaultWriter,
		faultTopic:          cfg.Consumer.DeadLetterTopic,
	}, nil
}

func NewEventConsumerGroup(cfg config.Kafka, hander EventHandler) (EventConsumerGroup, error) {
	faultWriter, err := skakfa.NewWriter(cfg.Authentication, cfg.Brokers, "", cfg.ClientID)
	if err != nil {
		return nil, err
	}

	consumerGroup := make(EventConsumerGroup)
	for _, topic := range cfg.Consumer.TopicMapping {
		if consumerGroup[topic] != nil {
			continue
		}
		consumer, err := NewEventConsumer(cfg, topic, hander, faultWriter)
		if err != nil {
			return nil, err
		}

		consumerGroup[topic] = consumer
	}

	return consumerGroup, nil
}

// EventProducer is the main structure for our event broker
type EventProducer struct {
	writer           *kafka.Writer
	unknowEventTopic string
	topicMapping     map[string]string // Map event type to Kafka topic
}

func (eb *EventProducer) HandleCloudEvent(ctx context.Context, event cloudevents.Event) cloudevents.Result {
	eventType := event.Type()
	topic, ignore := eb.resolveTopic(eventType)
	if ignore {
		log.Debug().Str("event-type", eventType).Str("ce-id", event.ID()).Msg("Ignoring unsupported Jenkins CDEvent type")
		return cloudevents.ResultACK
	}

	cloudEventBytes, err := event.MarshalJSON()
	if err != nil {
		log.Err(err).Msg("error marshalling Cloud Event")
		return cloudevents.ResultNACK
	}

	message := kafka.Message{
		Topic: topic,
		Key:   []byte(event.ID()),
		Value: cloudEventBytes,
	}

	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	startTime := time.Now()
	if err := eb.writer.WriteMessages(ctx, message); err != nil {
		log.Err(err).Str("topic", topic).Str("ce-id", event.ID()).Msg("error writing message to Kafka")
		return err
	}

	log.Debug().Str("topic", topic).Str("ce-id", event.ID()).
		Dur("duration", time.Since(startTime)).
		Msg("message written to Kafka")
	return cloudevents.ResultACK
}

type EventConsumerGroup map[string]*EventConsumer

func (ecs EventConsumerGroup) Close() {
	for _, ec := range ecs {
		if ec != nil {
			ec.Close()
		}
	}
}

// Start runs the EventConsumerGroup in parallel, starting each EventConsumer
// in a separate goroutine. It waits for all EventConsumers to finish before
// returning.
func (ecs EventConsumerGroup) Start(ctx context.Context, wg *sync.WaitGroup) {
	for _, ec := range ecs {
		if ec != nil {
			ec.Start(ctx, wg)
		}
	}
}

type eventReader interface {
	ReadMessage(context.Context) (kafka.Message, error)
	Close() error
}

type eventWriter interface {
	WriteMessages(context.Context, ...kafka.Message) error
	Close() error
}

type EventConsumer struct {
	reader              eventReader
	writer              eventWriter // legacy asynchronous dead letters
	testCaseFaultWriter eventWriter // synchronous, bounded testcase dead letters
	handler             EventHandler
	faultTopic          string
}

func newTestCaseFaultWriter(cfg config.Kafka) (*kafka.Writer, error) {
	writer, err := skakfa.NewWriter(cfg.Authentication, cfg.Brokers, "", cfg.ClientID)
	if err != nil {
		return nil, err
	}
	writer.Async = false
	writer.RequiredAcks = kafka.RequireAll
	writer.MaxAttempts = 1
	writer.BatchSize = 1
	writer.WriteTimeout = 5 * time.Second
	writer.ReadTimeout = 5 * time.Second
	writer.AllowAutoTopicCreation = false
	// Log only sanitized, event-correlated failures at the consumer boundary.
	writer.Logger = nil
	writer.ErrorLogger = nil
	return writer, nil
}

// consumer workers
func (ec *EventConsumer) Start(ctx context.Context, wg *sync.WaitGroup) {
	wg.Add(1)
	go func() {
		defer wg.Done()
		defer ec.Close()

		log.Info().Msg("Kafka consumer started")
		for {
			select {
			case <-ctx.Done():
				return
			default:
				msg, err := ec.reader.ReadMessage(ctx)
				if err != nil {
					log.Err(err).Msg("Error reading message")
					continue
				}

				var event cloudevents.Event
				if err := event.UnmarshalJSON(msg.Value); err != nil {
					// Decoder errors can embed the raw envelope. Its event type is
					// untrusted here; retain the legacy skip with Kafka correlation.
					log.Error().Str("topic", msg.Topic).Int("partition", msg.Partition).Int64("offset", msg.Offset).Msg("invalid CloudEvent envelope")
					continue
				}

				log.Debug().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Msg("received cloud event")

				if event.Type() == testcaserun.EventTypeTestCaseRunReport {
					// Keep ReadMessage's precommit. No requeue or retry of unknown
					// outcomes: only the testcase handler retries known unwritten SQL.
					if result := handleSafely(ctx, ec.handler, event); !cloudevents.IsACK(result) {
						ec.writeTestCaseDeadLetter(ctx, msg, event)
					}
					continue
				}

				result := ec.handler.Handle(event)
				if !cloudevents.IsACK(result) {
					log.Error().Err(err).Msg("error handling event")
					ec.writer.WriteMessages(ctx, kafka.Message{Topic: ec.faultTopic, Key: msg.Key, Value: msg.Value})
				}
			}
		}
	}()
}

func (ec *EventConsumer) writeTestCaseDeadLetter(ctx context.Context, msg kafka.Message, event cloudevents.Event) {
	logger := log.With().Str("ce-id", event.ID()).Str("ce-type", event.Type()).Str("topic", msg.Topic).Int("partition", msg.Partition).Int64("offset", msg.Offset).Logger()
	logger.Error().Msg("test case report handling failed")
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	if ec.testCaseFaultWriter == nil {
		logger.Error().Msg("test case dead letter write failed: writer unavailable; continuing after precommit")
		return
	}
	if err := ec.testCaseFaultWriter.WriteMessages(ctx, kafka.Message{Topic: ec.faultTopic, Key: msg.Key, Value: msg.Value}); err != nil {
		// Transport errors can contain credentials or payloads; never log raw errors.
		logger.Error().Msg("test case dead letter write failed; continuing after precommit")
		return
	}
	logger.Info().Msg("test case report written to existing dead letter")
}

func (ec *EventConsumer) Close() {
	if ec.reader != nil {
		ec.reader.Close()
	}
	if ec.writer != nil {
		ec.writer.Close()
	}
	if ec.testCaseFaultWriter != nil {
		ec.testCaseFaultWriter.Close()
	}
}
