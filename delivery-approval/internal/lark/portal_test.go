package lark

import (
	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
	"gopkg.in/yaml.v3"
	"strings"
	"testing"
)

func TestCardDestination(t *testing.T) {
	for _, enabled := range []string{"false", "true"} {
		cfg := *testConfig(t).Current()
		cfg.PublicURL = "https://approvals.example.com/dl/grants"
		if err := yaml.Unmarshal([]byte("portal_api: true\nportal_url: https://approvals.example.com/web/delivery\nportal_cards: "+enabled), &cfg); err != nil {
			t.Fatal(err)
		}
		if err := cfg.Validate(); err != nil {
			t.Fatal(err)
		}
		s := &larkServer{}
		c := testClientConfig(t, s, config.NewManager(&cfg))
		req := sampleRequest()
		cards, err := c.NotifyApproval(t.Context(), req)
		if err != nil {
			t.Fatal(err)
		}
		if err := c.UpdateApprovalCards(t.Context(), req, cards, "approved", "approver@example.com", ""); err != nil {
			t.Fatal(err)
		}
		base := cfg.PublicURL
		if enabled == "true" {
			base = "https://approvals.example.com/web/delivery"
		}
		for _, body := range []string{s.messages[0].content, s.patches[0].content} {
			if !strings.Contains(body, base+"/requests/"+req.ID) {
				t.Errorf("wrong card destination, enabled=%s", enabled)
			}
		}
	}
}
