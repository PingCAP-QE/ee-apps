package config

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"

	"github.com/goccy/go-yaml"

	"github.com/PingCAP-QE/ee-apps/cloudevents-server/pkg/kafka"
)

type Store struct {
	Driver string `yaml:"driver,omitempty" json:"driver,omitempty"`
	DSN    string `yaml:"dsn,omitempty" json:"dsn,omitempty"`
}

type LarkBotApp struct {
	AppID     string `yaml:"app_id,omitempty" json:"app_id,omitempty"`
	AppSecret string `yaml:"app_secret,omitempty" json:"app_secret,omitempty"`
}

// TektonNotification notify config for tekton run events, the `Type` and `Subject` is "AND" logic.
// NOTE: devbuild-triggered PipelineRun events (ce-context source matches
// `tibuild.pingcap.net/api[/v2]/devbuilds/*`) never notify their trigger user;
// they only use the receivers configured here, because tibuild-v2 already
// notifies the devbuild creator with its own card.
type TektonNotification struct {
	// EventType of the cloud event, if you want it send all types, set value as "*".
	EventType string `yaml:"event_type,omitempty" json:"event_type,omitempty"`
	// EventSubjectReg match regex of the cloud event, if you want it send for all
	//	subjects, set the value as "" or ".*".
	EventSubjectReg string `yaml:"event_subject_reg,omitempty" json:"event_subject_reg,omitempty"`
	// Receivers that will send to.
	Receivers []string `yaml:"receivers,omitempty" json:"receivers,omitempty"`
}

func (c *TektonNotification) IsMatched(typ, subject string) bool {
	if (c.EventType == "" || c.EventType == "*") || c.EventType == typ {
		if c.EventSubjectReg == "" {
			return true
		}

		ok, _ := regexp.MatchString(c.EventSubjectReg, subject)
		return ok
	}

	return false
}

type Tekton struct {
	DashboardBaseURL string               `yaml:"dashboard_base_url,omitempty" json:"dashboard_base_url,omitempty"`
	Lark             LarkBotApp           `yaml:"lark" json:"lark"`
	Notifications    []TektonNotification `yaml:"notifications,omitempty" json:"notifications,omitempty"`
}

type Kafka struct {
	Brokers        []string             `yaml:"brokers,omitempty" json:"brokers,omitempty"`
	ClientID       string               `yaml:"client_id,omitempty" json:"client_id,omitempty"`
	Authentication kafka.Authentication `yaml:"authentication" json:"authentication"`
	Producer       kafka.Producer       `yaml:"producer" json:"producer"`
	Consumer       kafka.Consumer       `yaml:"consumer" json:"consumer"`
}

type TestCaseRun struct {
	Store Store `yaml:"store" json:"store"`
}

// EventsIngress bounds and authenticates the CloudEvents write endpoint
// (`POST /events`), which is reachable from every pod in the cluster.
type EventsIngress struct {
	// SignatureKey is the shared secret the sender signs the request body with:
	// HMAC-SHA256 in the GitHub-compatible `X-Hub-Signature-256: sha256=<hex>`
	// header, the same scheme tibuild already uses for the Tekton EventListener.
	//
	// An empty value refuses every event unless AllowUnauthenticated is set,
	// because an unsigned receiver lets any in-cluster caller (including a
	// build pod running untrusted pull-request code) forge pipeline outcomes,
	// Kafka messages and Lark notifications.
	SignatureKey string `yaml:"signature_key,omitempty" json:"signature_key,omitempty"`
	// AllowUnauthenticated accepts unsigned events and logs a one-time warning.
	// It exists only to roll the sender out before the receiver; do not leave
	// it on.
	AllowUnauthenticated bool `yaml:"allow_unauthenticated,omitempty" json:"allow_unauthenticated,omitempty"`
	// MaxBodyBytes caps the request body; 0 means DefaultMaxBodyBytes.
	MaxBodyBytes int64 `yaml:"max_body_bytes,omitempty" json:"max_body_bytes,omitempty"`
}

// DefaultMaxBodyBytes is the event body cap used when MaxBodyBytes is unset.
// CloudEvents are small JSON documents; the cap keeps a single anonymous
// request from exhausting memory or the Kafka producer.
const DefaultMaxBodyBytes int64 = 1 << 20

// EffectiveMaxBodyBytes returns the configured cap or the default.
func (e EventsIngress) EffectiveMaxBodyBytes() int64 {
	if e.MaxBodyBytes > 0 {
		return e.MaxBodyBytes
	}
	return DefaultMaxBodyBytes
}

// Validate refuses a configuration that would leave the write endpoint open
// without saying so.
func (e EventsIngress) Validate() error {
	if e.SignatureKey == "" && !e.AllowUnauthenticated {
		return fmt.Errorf(
			"events.signature_key is required: set it to the shared secret the sender signs with, " +
				"or set events.allow_unauthenticated: true for a deliberate rollout window")
	}
	return nil
}

type Config struct {
	Kafka Kafka `yaml:"kafka" json:"kafka"`

	// service config fields.
	TestCaseRun *TestCaseRun  `yaml:"test_case_run,omitempty" json:"test_case_run,omitempty"`
	Tekton      *Tekton       `yaml:"tekton,omitempty" json:"tekton,omitempty"`
	Events      EventsIngress `yaml:"events,omitempty" json:"events,omitempty"`
}

func (c *Config) LoadFromFile(file string) error {
	content, err := os.ReadFile(file)
	if err != nil {
		return fmt.Errorf("failed to read file: %w", err)
	}

	ext := filepath.Ext(file)
	switch ext {
	case ".yaml", ".yml":
		return yaml.Unmarshal(content, c)
	case ".json":
		return json.Unmarshal(content, c)
	default:
		return fmt.Errorf("unsupported file format: %s", ext)
	}
}
