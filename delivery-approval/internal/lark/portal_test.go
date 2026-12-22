package lark

import (
	"strings"
	"testing"

	"github.com/PingCAP-QE/ee-apps/delivery-approval/internal/config"
)

func TestCardDestination(t *testing.T) {
	for _, given := range []string{"", "https://approvals.example.com/web/delivery"} {
		cfg := *testConfig(t).Current()
		cfg.PublicURL = "https://approvals.example.com/dl/grants"
		cfg.PortalURL = given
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
		base := "https://approvals.example.com/web/delivery"
		for _, body := range []string{s.messages[0].content, s.patches[0].content} {
			if !strings.Contains(body, base+"/requests/"+req.ID) {
				t.Errorf("wrong card destination, portal_url=%q", given)
			}
		}
	}
}
