package impl

import (
	"bytes"
	"encoding/json"
	"testing"

	gh "github.com/google/go-github/v93/github"
	"github.com/stretchr/testify/require"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
)

func TestBuilderImageInSignedEvents(t *testing.T) {
	const secret = "test-event-key"
	const image = "ghcr.io/pingcap-qe/cd/builders/pd:v1"
	for _, tc := range []struct{ name, override string }{
		{"default", ""}, {"override", image},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := t.Context()
			env := newAllowlistTestEnv(t, []string{"pingcap/pd"}, nil)
			s := env.service
			s.builderImageAllowlist = []string{"ghcr.io/pingcap-qe/cd/builders"}
			server, received := newCloudEventRecordingServer(t)
			client, err := newTektonCloudEventClient(server.URL, secret, s.logger)
			require.NoError(t, err)
			s.tektonCloudEventClient = client

			check := func() string {
				t.Helper()
				event := received()
				signature := event.header.Get(hubSignature256Header)
				require.NoError(t, gh.ValidateSignature(signature, event.body, []byte(secret)))
				var body struct {
					Tibuild map[string]string `json:"tibuild"`
				}
				require.NoError(t, json.Unmarshal(event.body, &body))
				want := map[string]string{"scenario": "dev"}
				if tc.override != "" {
					want["builderImage"] = tc.override
					changed := bytes.Replace(event.body, []byte(image), []byte(image+"-changed"), 1)
					require.Error(t, gh.ValidateSignature(signature, changed, []byte(secret)))
				}
				require.Equal(t, want, body.Tibuild)
				require.Equal(t, tc.override, event.header.Get("ce-paramBuilderImage"))
				subject := event.header.Get("ce-subject")
				require.Equal(t, "tibuild.pingcap.net/api/v2/builds/dev/"+subject, event.header.Get("ce-source"))
				return subject
			}
			_, err = s.Create(ctx, &devbuild.CreatePayload{
				Request:   &devbuild.DevBuildSpec{Product: "pd", GitRef: "branch/main", Platform: "linux/amd64", BuilderImg: &tc.override},
				CreatedBy: stringPtr("tester@example.com"),
			})
			require.NoError(t, err)
			first := check()
			id := env.db.DevBuild.Query().OnlyIDX(ctx)
			env.db.DevBuild.UpdateOneID(id).SetStatus("SUCCESS").SaveX(ctx)
			_, err = s.Rerun(ctx, &devbuild.RerunPayload{Scenario: "dev", ID: id})
			require.NoError(t, err)
			require.NotEqual(t, first, check())
		})
	}
}
