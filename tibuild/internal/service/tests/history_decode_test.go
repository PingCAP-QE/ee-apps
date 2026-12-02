package impl_test

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"

	goahttp "goa.design/goa/v3/http"

	devbuildclient "github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/http/devbuild/client"
)

// The generated client validates every element it decodes against the design
// enum. A row written before Jenkins was retired still carries
// pipelineEngine=jenkins, so reads must keep decoding: narrowing that enum
// breaks get/list for the whole page, not just the legacy build.
func TestHistoricalJenkinsResponseStillDecodes(t *testing.T) {
	body := `{"id":1,"meta":{"createdBy":"user@example.com","createdAt":"2026-01-01T00:00:00Z","updatedAt":"2026-01-01T00:00:00Z"},"spec":{"product":"pd","edition":"community","gitRef":"branch/master","pipelineEngine":"jenkins"},"status":{"status":"SUCCESS"}}`
	decoder := func(resp *http.Response) goahttp.Decoder {
		return json.NewDecoder(resp.Body)
	}

	for _, tc := range []struct {
		name string
		body string
		get  func(*http.Response) (any, error)
	}{
		{"get", body, devbuildclient.DecodeGetResponse(decoder, false)},
		{"list", "[" + body + "]", devbuildclient.DecodeListResponse(decoder, false)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resp := &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(tc.body))}
			if _, err := tc.get(resp); err != nil {
				t.Fatalf("historical build response must remain readable: %v", err)
			}
		})
	}
}
