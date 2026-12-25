package handler

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	lark "github.com/larksuite/oapi-sdk-go/v3"
	"github.com/larksuite/oapi-sdk-go/v3/event/dispatcher"
	larkim "github.com/larksuite/oapi-sdk-go/v3/service/im/v1"

	"github.com/PingCAP-QE/ee-apps/chatops-lark/pkg/config"
)

func announcementFixture(t *testing.T, addr, version string, opts ...lark.ClientOptionFunc) *Announcements {
	t.Helper()
	cfg := &config.Config{AppID: "test-app", AppSecret: "test-secret", Announcement: config.AnnouncementConfig{
		Enabled: true, Version: version, Title: "Updates", Content: "Line 1\nLine 2", RedisURL: "redis://" + addr,
	}}
	a, err := NewAnnouncements(cfg, opts...)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(a.Close)
	return a
}

func TestAnnouncementReplicasAndVersions(t *testing.T) {
	db := miniredis.RunT(t)
	var calls atomic.Int32
	replica := func(version string) *Announcements {
		a := announcementFixture(t, db.Addr(), version)
		a.send = func(context.Context, string, string) error { calls.Add(1); return nil }
		return a
	}
	a, b := replica("1"), replica("1")
	deliver := func(h *Announcements, tenant, user string) {
		if err := h.deliver(context.Background(), tenant, user, "chat"); err != nil {
			t.Error(err)
		}
	}
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); deliver([]*Announcements{a, b}[i%2], "tenant", "user") }()
	}
	wg.Wait()
	db.FastForward(24 * time.Hour)
	deliver(replica("1"), "tenant", "user")
	if calls.Load() != 1 {
		t.Fatalf("same version sent %d times", calls.Load())
	}
	deliver(a, "tenant", "another")
	deliver(a, "other", "user")
	deliver(replica("2"), "tenant", "user")
	if calls.Load() != 4 {
		t.Fatalf("expected 4 deliveries, got %d", calls.Load())
	}
}

func TestAnnouncementRetryAndLeaseOwnership(t *testing.T) {
	db := miniredis.RunT(t)
	a := announcementFixture(t, db.Addr(), "1")
	var id string
	failed := errors.New("send failed")
	a.send = func(_ context.Context, chat, key string) error {
		if id == "" {
			id = key
			return failed
		}
		if key != id {
			t.Error("retry changed Lark UUID")
		}
		db.FastForward(time.Minute)
		db.Set("chatops-lark:announcement:"+key, "new-owner")
		return nil
	}
	attempt := func() error { return a.deliver(context.Background(), "tenant", "user", "chat") }
	if err := attempt(); !errors.Is(err, failed) {
		t.Fatalf("send error: %v", err)
	}
	if err := attempt(); err == nil {
		t.Fatal("expected lost lease")
	}
	if v, _ := db.Get("chatops-lark:announcement:" + id); v != "new-owner" {
		t.Fatal("stale worker overwrote lease")
	}
}

func TestAnnouncementEvents(t *testing.T) {
	db := miniredis.RunT(t)
	a := announcementFixture(t, db.Addr(), "1")
	sent := make(chan string, 5)
	a.send = func(_ context.Context, chat, id string) error { sent <- chat; return nil }
	disabled, err := NewAnnouncements(&config.Config{})
	if err != nil || disabled != nil {
		t.Fatal("expected disabled by default")
	}
	dispatch := func(h *Announcements, eventType, body string) {
		t.Helper()
		d := dispatcher.NewEventDispatcher("", "").OnP2ChatAccessEventBotP2pChatEnteredV1(h.OnEnter).
			OnP2MessageReceiveV1(func(ctx context.Context, e *larkim.P2MessageReceiveV1) error {
				h.OnMessage(ctx, e)
				return nil
			})
		payload := fmt.Sprintf(`{"schema":"2.0","header":{"event_type":"%s","tenant_key":"tenant"},"event":%s}`, eventType, body)
		if _, err := d.Do(context.Background(), []byte(payload)); err != nil {
			t.Fatal(err)
		}
	}
	const enter = "im.chat.access_event.bot_p2p_chat_entered_v1"
	const entry = `{"chat_id":"chat","operator_id":{"open_id":"user1"}}`
	message := func(h *Announcements, chatType, kind, user string) {
		dispatch(h, "im.message.receive_v1", fmt.Sprintf(`{
            "message":{"chat_id":"chat","chat_type":"%s"},
            "sender":{"sender_type":"%s","sender_id":{"open_id":"%s"}}
        }`, chatType, kind, user))
	}
	dispatch(disabled, enter, entry)
	message(disabled, "p2p", "user", "user1")
	dispatch(a, enter, "{}")
	message(a, "group", "user", "user1")
	message(a, "p2p", "app", "user1")
	if len(a.slots) != 0 || len(sent) != 0 {
		t.Fatal("unexpected delivery")
	}
	wait := func(want int) {
		deadline := time.Now().Add(3 * time.Second)
		for len(a.slots) > 0 && time.Now().Before(deadline) {
			time.Sleep(time.Millisecond)
		}
		if len(a.slots) != 0 || len(sent) != want {
			t.Fatalf("sent %d, want %d", len(sent), want)
		}
	}
	dispatch(a, enter, entry)
	wait(1)
	message(a, "p2p", "user", "user1")
	wait(1)
	message(a, "p2p", "user", "user2")
	wait(2)
}

func TestAnnouncementLarkRequest(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/open-apis/auth/v3/tenant_access_token/internal" {
			fmt.Fprint(w, `{"code":0,"tenant_access_token":"test","expire":7200}`)
			return
		}
		if r.URL.Path != "/open-apis/im/v1/messages" || r.URL.Query().Get("receive_id_type") != "chat_id" {
			t.Errorf("unexpected endpoint %s", r.URL)
		}
		var body map[string]string
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if body["receive_id"] != "chat" || body["msg_type"] != "interactive" || body["uuid"] == "" || !json.Valid([]byte(body["content"])) {
			t.Errorf("unexpected request %v", body)
		}
		if calls.Add(1) == 1 {
			fmt.Fprint(w, `{"code":999,"msg":"failed"}`)
			return
		}
		fmt.Fprint(w, `{"code":0}`)
	}))
	defer server.Close()
	a := announcementFixture(t, miniredis.RunT(t).Addr(), "1", lark.WithOpenBaseUrl(server.URL))
	attempt := func() error { return a.deliver(context.Background(), "tenant", "user", "chat") }
	if attempt() == nil {
		t.Fatal("expected Lark rejection")
	}
	if err := attempt(); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 2 {
		t.Fatal("missing retry")
	}
}

func TestAnnouncementStoreFailure(t *testing.T) {
	db := miniredis.RunT(t)
	a := announcementFixture(t, db.Addr(), "1")
	a.send = func(context.Context, string, string) error { t.Fatal("sent without a lease"); return nil }
	db.SetError("ERR unavailable")
	if err := a.deliver(context.Background(), "tenant", "user", "chat"); err == nil {
		t.Fatal("expected store failure")
	}
}
