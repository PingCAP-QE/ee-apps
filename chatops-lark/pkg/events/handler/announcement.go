package handler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/google/uuid"
	lark "github.com/larksuite/oapi-sdk-go/v3"
	larkim "github.com/larksuite/oapi-sdk-go/v3/service/im/v1"
	"github.com/redis/go-redis/v9"
	"github.com/rs/zerolog/log"

	"github.com/PingCAP-QE/ee-apps/chatops-lark/pkg/config"
)

// Announcements shares a delivery ledger across the two private chat event handlers.
type Announcements struct {
	store          *redis.Client
	appID, version string
	send           func(context.Context, string, string) error
	slots          chan struct{}
}

// NewAnnouncements returns a nil, inactive handler when announcements are disabled.
func NewAnnouncements(cfg *config.Config, clientOpts ...lark.ClientOptionFunc) (*Announcements, error) {
	a := cfg.Announcement
	if !a.Enabled {
		return nil, nil
	}
	opts, err := redis.ParseURL(a.RedisURL)
	if err != nil {
		return nil, errors.New("invalid announcement.redis_url")
	}
	opts.ContextTimeoutEnabled = true
	card, err := json.Marshal(map[string]any{
		"header":   map[string]any{"template": "blue", "title": map[string]string{"tag": "plain_text", "content": a.Title}},
		"elements": []any{map[string]any{"tag": "div", "text": map[string]string{"tag": "plain_text", "content": a.Content}}},
	})
	if err != nil {
		return nil, err
	}
	client := lark.NewClient(cfg.AppID, cfg.AppSecret, clientOpts...)
	return &Announcements{
		store:   redis.NewClient(opts),
		appID:   cfg.AppID,
		version: a.Version,
		slots:   make(chan struct{}, 32),
		send: func(ctx context.Context, chat, id string) error {
			body := larkim.NewCreateMessageReqBodyBuilder().ReceiveId(chat).MsgType(larkim.MsgTypeInteractive).Content(string(card)).Uuid(id).Build()
			req := larkim.NewCreateMessageReqBuilder().ReceiveIdType(larkim.ReceiveIdTypeChatId).Body(body).Build()
			resp, err := client.Im.Message.Create(ctx, req)
			if err != nil {
				return err
			}
			if !resp.Success() {
				return fmt.Errorf("announcement rejected by Lark (code %d)", resp.Code)
			}
			return nil
		},
	}, nil
}

func (a *Announcements) Close() {
	if a != nil {
		_ = a.store.Close()
	}
}

func (a *Announcements) OnEnter(ctx context.Context, e *larkim.P2ChatAccessEventBotP2pChatEnteredV1) error {
	if a != nil && e != nil && e.Event != nil && e.Event.OperatorId != nil {
		a.schedule(ctx, e.EventV2Base.TenantKey(), e.Event.OperatorId.OpenId, e.Event.ChatId)
	}
	return nil
}

func (a *Announcements) OnMessage(ctx context.Context, e *larkim.P2MessageReceiveV1) {
	if a == nil || e == nil || e.Event == nil {
		return
	}
	msg, sender := e.Event.Message, e.Event.Sender
	if msg == nil || msg.ChatType == nil || *msg.ChatType != "p2p" {
		return
	}
	if sender == nil || sender.SenderType == nil || *sender.SenderType != "user" || sender.SenderId == nil {
		return
	}
	a.schedule(ctx, e.EventV2Base.TenantKey(), sender.SenderId.OpenId, msg.ChatId)
}

// Never delay WebSocket acknowledgements or command processing for an announcement.
func (a *Announcements) schedule(ctx context.Context, tenant string, user, chat *string) {
	if tenant == "" || user == nil || *user == "" || chat == nil || *chat == "" {
		return
	}
	select {
	case a.slots <- struct{}{}:
	default:
		log.Warn().Msg("Announcement workers busy, deferring until next interaction")
		return
	}
	go func(openID, chatID string) {
		defer func() { <-a.slots }()
		if err := a.deliver(context.WithoutCancel(ctx), tenant, openID, chatID); err != nil {
			log.Error().Err(err).Msg("Announcement delivery failed")
		}
	}(*user, *chat)
}

// A stale worker must not release another replica's lease or overwrite its receipt.
var finishDelivery = redis.NewScript(`
if redis.call("GET", KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] == "sent" then
 redis.call("SET", KEYS[1], "sent")
else
 redis.call("DEL", KEYS[1])
end
return 1
`)

func (a *Announcements) deliver(ctx context.Context, tenant, user, chat string) error {
	id := uuid.NewSHA1(uuid.NameSpaceURL, []byte(a.appID+"\x00"+tenant+"\x00"+user+"\x00"+a.version)).String()
	key := "chatops-lark:announcement:" + id
	lease := uuid.NewString()
	work, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ok, err := a.store.SetNX(work, key, lease, 30*time.Second).Result()
	if err != nil || !ok {
		return err
	}
	sendErr := a.send(work, chat, id)
	state := "sent"
	if sendErr != nil {
		state = "retry"
	}
	finish, stop := context.WithTimeout(ctx, 3*time.Second)
	defer stop()
	n, err := finishDelivery.Run(finish, a.store, []string{key}, lease, state).Int()
	if err == nil && n != 1 {
		err = errors.New("announcement lease expired")
	}
	return errors.Join(sendErr, err)
}
