package lark

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"path"
	"strings"
	"sync"
	"testing"
	"time"

	larksuite "github.com/larksuite/oapi-sdk-go/v3"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/delivery"
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/store"
)

type larkServer struct {
	mu            sync.Mutex
	messages      []sentMessage
	urgent        []string
	patches       []patchedMessage
	batches       int
	failCode      int
	failReceiveID string
	failAll       bool
	failPatch     bool
}

type patchedMessage struct {
	messageID string
	content   string
}

type sentMessage struct {
	receiveIDType string
	receiveID     string
	content       string
}

func (s *larkServer) handler() http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.Contains(r.URL.Path, "/auth/v3/"):
			_, _ = io.WriteString(w, `{"code":0,"tenant_access_token":"tenant-token","app_access_token":"app-token","expire":7200}`)
		case strings.HasSuffix(r.URL.Path, "/contact/v3/users/batch_get_id"):
			var body struct {
				Emails []string `json:"emails"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			s.mu.Lock()
			s.batches++
			s.mu.Unlock()
			users := make([]map[string]string, 0, len(body.Emails))
			for _, email := range body.Emails {
				switch email {
				case "approver@example.com":
					users = append(users, map[string]string{"user_id": "ou-approver", "email": email})
				case "second@example.com":
					users = append(users, map[string]string{"user_id": "ou-second", "email": email})
				case "requester@example.com":
					users = append(users, map[string]string{"user_id": "ou-requester", "email": email})
				}
			}
			_ = json.NewEncoder(w).Encode(map[string]any{"code": 0, "data": map[string]any{"user_list": users}})
		case r.Method == http.MethodPatch && strings.Contains(r.URL.Path, "/im/v1/messages/") && !strings.Contains(r.URL.Path, "/urgent_app"):
			var body struct {
				Content string `json:"content"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			s.mu.Lock()
			s.patches = append(s.patches, patchedMessage{messageID: path.Base(r.URL.Path), content: body.Content})
			fail := s.failPatch
			s.mu.Unlock()
			if fail {
				_, _ = io.WriteString(w, `{"code":999,"msg":"failed"}`)
				return
			}
			_, _ = io.WriteString(w, `{"code":0,"data":{}}`)
		case strings.Contains(r.URL.Path, "/urgent_app"):
			s.mu.Lock()
			s.urgent = append(s.urgent, r.URL.Path)
			s.mu.Unlock()
			_, _ = io.WriteString(w, `{"code":0,"data":{}}`)
		case strings.HasSuffix(r.URL.Path, "/im/v1/messages"):
			var body struct {
				ReceiveID string `json:"receive_id"`
				Content   string `json:"content"`
			}
			_ = json.NewDecoder(r.Body).Decode(&body)
			s.mu.Lock()
			s.messages = append(s.messages, sentMessage{receiveIDType: r.URL.Query().Get("receive_id_type"), receiveID: body.ReceiveID, content: body.Content})
			s.mu.Unlock()
			if s.failAll || s.failCode != 0 || (s.failReceiveID != "" && body.ReceiveID == s.failReceiveID) {
				_, _ = io.WriteString(w, `{"code":999,"msg":"failed"}`)
				return
			}
			_, _ = io.WriteString(w, `{"code":0,"data":{"message_id":"om-1"}}`)
		default:
			http.NotFound(w, r)
		}
	}
}

func testConfig(t *testing.T) *config.Manager {
	t.Helper()
	cfg := config.Default()
	cfg.PublicURL = "https://approvals.example.com"
	cfg.DLBaseURL = "http://dl-management:80"
	cfg.OIDCClientID = "audience"
	cfg.AllowedEmailDomains = []string{"example.com"}
	cfg.ApproverEmails = []string{"approver@example.com"}
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	return config.NewManager(cfg)
}

func testClient(t *testing.T, s *larkServer) *Client {
	return testClientConfig(t, s, testConfig(t))
}

func testClientConfig(t *testing.T, s *larkServer, cfg *config.Manager) *Client {
	t.Helper()
	server := httptest.NewServer(s.handler())
	t.Cleanup(server.Close)
	api := larksuite.NewClient("app-id", "app-secret", larksuite.WithOpenBaseUrl(server.URL))
	c, err := New(api, "oc-chat", cfg, true, nil)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func testConfigTwoApprovers(t *testing.T) *config.Manager {
	t.Helper()
	cfg := config.Default()
	cfg.PublicURL = "https://approvals.example.com"
	cfg.DLBaseURL = "http://dl-management:80"
	cfg.OIDCClientID = "audience"
	cfg.AllowedEmailDomains = []string{"example.com"}
	cfg.ApproverEmails = []string{"approver@example.com", "second@example.com"}
	if err := cfg.Validate(); err != nil {
		t.Fatal(err)
	}
	return config.NewManager(cfg)
}

func sampleRequest() *store.Request {
	return &store.Request{
		ID: "req-1", RequesterEmail: "requester@example.com", TTLSeconds: 3600,
		ExpiresAt: time.Now().UTC().Add(time.Hour),
		Files: []store.File{
			{Repository: "r.example.com/a", Tag: "v1", Filename: "a.tar.gz"},
			{Repository: "r.example.com/a", Tag: "v1", Filename: "b.tar.gz"},
		},
	}
}

func TestApprovalCardListsEveryTarget(t *testing.T) {
	req := sampleRequest()
	req.Files = []store.File{
		{Repository: "r.example.com/a", Tag: "v1", Filename: "a.tar.gz"},
		{Repository: "r.example.com/b", Tag: "v2", Filename: "b.tar.gz"},
	}
	content, err := json.Marshal(pendingCard("https://approvals.example.com", req))
	if err != nil {
		t.Fatal(err)
	}
	body := string(content)
	// A request may span repositories, so each file is listed with its own
	// repository and tag instead of one repository/tag header.
	for _, want := range []string{"r.example.com/a v1 a.tar.gz", "r.example.com/b v2 b.tar.gz"} {
		if !strings.Contains(body, want) {
			t.Fatalf("card missing target %q: %s", want, body)
		}
	}
	if strings.Contains(body, "Repository:") || strings.Contains(body, "Files:") {
		t.Fatalf("card still shows a single repository/tag: %s", body)
	}
}

func TestNotifyApprovalSendsCardAndBuzz(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	if _, err := c.NotifyApproval(context.Background(), sampleRequest()); err != nil {
		t.Fatal(err)
	}
	if len(s.messages) != 1 || s.messages[0].receiveIDType != "chat_id" || s.messages[0].receiveID != "oc-chat" {
		t.Fatalf("messages = %+v", s.messages)
	}
	if strings.Contains(s.messages[0].content, "dl.pingcap.net") {
		t.Fatalf("approval card contains a download URL: %s", s.messages[0].content)
	}
	if !strings.Contains(s.messages[0].content, "approvals.example.com") {
		t.Fatalf("approval card missing review link: %s", s.messages[0].content)
	}
	if len(s.urgent) != 1 || !strings.Contains(s.urgent[0], "om-1") {
		t.Fatalf("urgent = %v", s.urgent)
	}
}

func TestNotifySendsLinksAndCachesOpenID(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	links := []delivery.Link{
		{File: store.File{Filename: "a.tar.gz", Repository: "r.example.com/a", Tag: "v1"}, URL: "https://dl.example.com/d/one"},
		{File: store.File{Filename: "b.tar.gz", Repository: "r.example.com/a", Tag: "v1"}, URL: "https://dl.example.com/d/two"},
	}
	if err := c.Notify(context.Background(), sampleRequest(), links); err != nil {
		t.Fatal(err)
	}
	if err := c.Notify(context.Background(), sampleRequest(), links); err != nil {
		t.Fatal(err)
	}
	if len(s.messages) != 2 || !strings.Contains(s.messages[0].content, "https://dl.example.com/d/one") {
		t.Fatalf("messages = %+v", s.messages)
	}
	if s.batches != 1 {
		t.Fatalf("batch lookups = %d, want 1 (cache)", s.batches)
	}
}

func TestNotifyUnknownUser(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	req := sampleRequest()
	req.RequesterEmail = "unknown@example.com"
	if err := c.Notify(context.Background(), req, []delivery.Link{{URL: "https://dl.example.com/d/x"}}); err == nil {
		t.Fatal("unknown user accepted")
	}
}

func TestNotifyError(t *testing.T) {
	s := &larkServer{failCode: 999}
	c := testClient(t, s)
	if err := c.Notify(context.Background(), sampleRequest(), []delivery.Link{{URL: "https://dl.example.com/d/x"}}); err == nil {
		t.Fatal("lark error accepted")
	}
}

func TestNotifyApprovalDMsEachApprover(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	c.chatID = ""
	if _, err := c.NotifyApproval(context.Background(), sampleRequest()); err != nil {
		t.Fatal(err)
	}
	if len(s.messages) != 1 || s.messages[0].receiveIDType != "open_id" || s.messages[0].receiveID != "ou-approver" {
		t.Fatalf("messages = %+v", s.messages)
	}
	if !strings.Contains(s.messages[0].content, "approvals.example.com") {
		t.Fatalf("DM card missing review link: %s", s.messages[0].content)
	}
	if len(s.urgent) != 0 {
		t.Fatalf("DM mode should not call urgent: %v", s.urgent)
	}
}

func TestNewValidation(t *testing.T) {
	if _, err := New(nil, "chat", testConfig(t), false, nil); err == nil {
		t.Fatal("nil api accepted")
	}
	if _, err := NewDefault("", "", "chat", testConfig(t), false, nil); err == nil {
		t.Fatal("missing credentials accepted")
	}
	if _, err := NewDefault("id", "secret", "", testConfig(t), false, nil); err != nil {
		t.Fatalf("empty chat should enable per-approver DM: %v", err)
	}
}

func TestNotifyDecisionAndFailure(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	if err := c.NotifyDecision(context.Background(), sampleRequest(), "rejected", "not eligible"); err != nil {
		t.Fatal(err)
	}
	if err := c.NotifyFailure(context.Background(), sampleRequest(), "notify_failed"); err != nil {
		t.Fatal(err)
	}
	if len(s.messages) != 2 {
		t.Fatalf("messages = %+v", s.messages)
	}
	if !strings.Contains(s.messages[0].content, "rejected") || !strings.Contains(s.messages[0].content, "not eligible") {
		t.Fatalf("decision message = %s", s.messages[0].content)
	}
	if !strings.Contains(s.messages[1].content, "delivery failed") && !strings.Contains(s.messages[1].content, "Delivery for request") {
		t.Fatalf("failure message = %s", s.messages[1].content)
	}
}

func TestNotifyApprovalDMAttemptsAllAfterPartialFailure(t *testing.T) {
	s := &larkServer{failReceiveID: "ou-approver"}
	c := testClientConfig(t, s, testConfigTwoApprovers(t))
	c.chatID = ""
	if _, err := c.NotifyApproval(context.Background(), sampleRequest()); err != nil {
		t.Fatalf("partial DM failure should not fail the request: %v", err)
	}
	if len(s.messages) != 2 {
		t.Fatalf("messages = %d, want 2 attempts", len(s.messages))
	}
	for _, msg := range s.messages {
		if msg.receiveIDType != "open_id" {
			t.Fatalf("receive type = %q", msg.receiveIDType)
		}
	}
}

func TestNotifyApprovalDMFailsWhenEveryApproverFails(t *testing.T) {
	s := &larkServer{failAll: true}
	c := testClientConfig(t, s, testConfigTwoApprovers(t))
	c.chatID = ""
	if _, err := c.NotifyApproval(context.Background(), sampleRequest()); err == nil {
		t.Fatal("expected total DM failure")
	}
	if len(s.messages) != 2 {
		t.Fatalf("messages = %d, want 2 attempts", len(s.messages))
	}
}

func TestPendingCardIsPatchable(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	if _, err := c.NotifyApproval(context.Background(), sampleRequest()); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(s.messages[0].content, `"update_multi":true`) {
		t.Fatalf("card must be patchable: %s", s.messages[0].content)
	}
	if !strings.Contains(s.messages[0].content, "TTL: 1h0m0s") {
		t.Fatalf("card should show a human TTL: %s", s.messages[0].content)
	}
}

func TestUpdateApprovalCardsPatchesEveryCard(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	req := sampleRequest()
	req.Status = store.StatusApproved
	decided := time.Now().UTC()
	req.DecidedAt = &decided

	cards := []store.ApprovalCard{
		{ApproverEmail: "approver@example.com", MessageID: "om-1"},
		{ApproverEmail: "second@example.com", MessageID: "om-2"},
	}
	if err := c.UpdateApprovalCards(context.Background(), req, cards, string(store.StatusApproved), "approver@example.com", "looks good"); err != nil {
		t.Fatalf("update: %v", err)
	}
	if len(s.patches) != 2 {
		t.Fatalf("patches = %d, want 2", len(s.patches))
	}
	for _, patch := range s.patches {
		if !strings.Contains(patch.content, "**Approved** by approver@example.com") {
			t.Fatalf("patch body missing decision: %s", patch.content)
		}
		if !strings.Contains(patch.content, "Decision note: looks good") {
			t.Fatalf("patch body missing the decision note: %s", patch.content)
		}
		if !strings.Contains(patch.content, `"template":"green"`) {
			t.Fatalf("approved card should be green: %s", patch.content)
		}
		if !strings.Contains(patch.content, "View approved request") {
			t.Fatalf("button label should state the outcome: %s", patch.content)
		}
		if strings.Contains(patch.content, "Review and approve") {
			t.Fatalf("decided card must not keep the approve button: %s", patch.content)
		}
	}
}

func TestUpdateApprovalCardsToleratesFailure(t *testing.T) {
	s := &larkServer{failPatch: true}
	c := testClient(t, s)
	cards := []store.ApprovalCard{{MessageID: "om-1"}}
	if err := c.UpdateApprovalCards(context.Background(), sampleRequest(), cards, string(store.StatusRejected), "approver@example.com", ""); err == nil {
		t.Fatal("expected an error when every patch fails")
	}
	if err := c.UpdateApprovalCards(context.Background(), sampleRequest(), nil, "approved", "", ""); err != nil {
		t.Fatalf("no cards must be a no-op: %v", err)
	}
}

func TestDecidedCardStates(t *testing.T) {
	decided := time.Date(2026, 11, 25, 7, 2, 0, 0, time.UTC)
	cases := []struct {
		outcome  store.Status
		actor    string
		template string
		state    string
		button   string
	}{
		{store.StatusApproved, "approver@example.com", "green", "Approved", "View approved request"},
		{store.StatusRejected, "approver@example.com", "red", "Rejected", "View rejected request"},
		{store.StatusRevoked, "requester@example.com", "orange", "Revoked", "View revoked request"},
		{store.StatusExpired, "", "grey", "Expired", "View expired request"},
	}
	for _, tc := range cases {
		req := sampleRequest()
		req.Status = tc.outcome
		req.DecidedAt = &decided
		content, err := json.Marshal(decidedCard("https://approvals.example.com", req, string(tc.outcome), tc.actor, ""))
		if err != nil {
			t.Fatal(err)
		}
		body := string(content)
		for _, want := range []string{
			`"template":"` + tc.template + `"`,
			"**" + tc.state + "**",
			tc.button,
		} {
			if !strings.Contains(body, want) {
				t.Fatalf("%s card missing %q: %s", tc.outcome, want, body)
			}
		}
		if strings.Contains(body, "Review and approve") {
			t.Fatalf("%s card still offers approval: %s", tc.outcome, body)
		}
	}
}

func TestExpiredCardExplainsDeadLinks(t *testing.T) {
	decided := time.Date(2026, 11, 25, 7, 2, 0, 0, time.UTC)
	req := sampleRequest()
	req.DecidedAt = &decided
	content, err := json.Marshal(decidedCard("https://approvals.example.com", req, string(store.StatusExpired), "", ""))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(content), "no longer work") {
		t.Fatalf("expired card should say the links are dead: %s", content)
	}
}

func TestNotifyExpiredTellsTheRequester(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	req := sampleRequest()
	req.Status = store.StatusExpired
	req.ExpiresAt = time.Date(2026, 11, 25, 7, 2, 0, 0, time.UTC)

	if err := c.NotifyExpired(context.Background(), req, true); err != nil {
		t.Fatal(err)
	}
	if len(s.messages) != 1 || s.messages[0].receiveID != "ou-requester" || s.messages[0].receiveIDType != "open_id" {
		t.Fatalf("messages = %+v", s.messages)
	}
	body := s.messages[0].content
	if !strings.Contains(body, "expired at 2026-11-25 07:02 UTC") {
		t.Fatalf("missing expiry time: %s", body)
	}
	if !strings.Contains(body, "no longer work") {
		t.Fatalf("an approved request should say its links are dead: %s", body)
	}
	if strings.Contains(body, "/d/") {
		t.Fatalf("expiry message must not carry a download link: %s", body)
	}
}

func TestNotifyExpiredForPendingRequest(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	req := sampleRequest()
	req.ExpiresAt = time.Date(2026, 11, 25, 7, 2, 0, 0, time.UTC)

	if err := c.NotifyExpired(context.Background(), req, false); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(s.messages[0].content, "no longer work") {
		t.Fatalf("a pending request never had links: %s", s.messages[0].content)
	}
}

func sentText(t *testing.T, content string) string {
	t.Helper()
	var body struct {
		Text string `json:"text"`
	}
	if err := json.Unmarshal([]byte(content), &body); err != nil {
		t.Fatalf("decode message body %q: %v", content, err)
	}
	return body.Text
}

func TestNotifyPrintsSHA256UnderEachLink(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	first := strings.Repeat("a", 64)
	second := strings.Repeat("b", 64)
	links := []delivery.Link{
		{File: store.File{Filename: "a.tar.gz", Repository: "r.example.com/a", Tag: "v1"}, URL: "https://dl.example.com/d/one", DigestHex: first},
		{File: store.File{Filename: "b.tar.gz", Repository: "r.example.com/a", Tag: "v1"}, URL: "https://dl.example.com/d/two", DigestHex: second},
	}
	if err := c.Notify(context.Background(), sampleRequest(), links); err != nil {
		t.Fatal(err)
	}
	if len(s.messages) != 1 {
		t.Fatalf("messages = %+v", s.messages)
	}
	text := sentText(t, s.messages[0].content)
	a := "a.tar.gz (r.example.com/a/v1): https://dl.example.com/d/one"
	b := "b.tar.gz (r.example.com/a/v1): https://dl.example.com/d/two"
	if !strings.Contains(text, a+"\n  sha256: "+first+"\n") {
		t.Fatalf("missing checksum under the first link:\n%s", text)
	}
	if !strings.Contains(text, b+"\n  sha256: "+second+"\n") {
		t.Fatalf("missing checksum under the second link:\n%s", text)
	}
	if strings.Index(text, a) > strings.Index(text, b) {
		t.Fatalf("links are out of order:\n%s", text)
	}
	if !strings.Contains(text, "\n\nRequest req-1 expires at ") {
		t.Fatalf("expiry line moved or lost:\n%s", text)
	}
}

func TestNotifyOmitsSHA256WhenUnknown(t *testing.T) {
	s := &larkServer{}
	c := testClient(t, s)
	links := []delivery.Link{
		{File: store.File{Filename: "a.tar.gz", Repository: "r.example.com/a", Tag: "v1"}, URL: "https://dl.example.com/d/one"},
		{File: store.File{Filename: "b.tar.gz", Repository: "r.example.com/a", Tag: "v1"}, URL: "https://dl.example.com/d/two", DigestHex: strings.Repeat("c", 64)},
	}
	if err := c.Notify(context.Background(), sampleRequest(), links); err != nil {
		t.Fatal(err)
	}
	text := sentText(t, s.messages[0].content)
	if strings.Count(text, "sha256:") != 1 {
		t.Fatalf("unknown digest should be omitted, got:\n%s", text)
	}
	if !strings.Contains(text, "a.tar.gz (r.example.com/a/v1): https://dl.example.com/d/one\n\nb.tar.gz") {
		t.Fatalf("file without a checksum must stay one link line:\n%s", text)
	}
}
