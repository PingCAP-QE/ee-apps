package impl

import (
	"encoding/json"
	"testing"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent"
	entdevbuild "github.com/PingCAP-QE/ee-apps/tibuild/internal/database/ent/devbuild"
	ceprotocol "github.com/cloudevents/sdk-go/v2/protocol"
	gh "github.com/google/go-github/v93/github"
	"github.com/stretchr/testify/require"
)

func TestUnifiedBuildEventTypesAndSignedScene(t *testing.T) {
	for _, scene := range []struct {
		name, want string
		stored     *entdevbuild.Scenario
		legacy     bool
	}{
		{"dev", "dev", new(entdevbuild.ScenarioDev), false},
		{"hotfix", "hotfix", new(entdevbuild.ScenarioHotfix), false},
		{"legacy-dev", "dev", nil, false},
		{"legacy-hotfix", "hotfix", nil, true},
		{"gsa", "gsa", new(entdevbuild.ScenarioGsa), false},
	} {
		for _, source := range []struct{ ref, action string }{
			{"branch/master", "push"}, {"tag/v8.5.6", "create"}, {"pull/42", "pull_request"}, {"commit/" + allowlistTestSHA, "push"},
		} {
			if scene.want == "gsa" && source.action != "pull_request" {
				continue
			}
			t.Run(scene.name+"/"+source.ref, func(t *testing.T) {
				record := &ent.DevBuild{ID: 42, Product: "tidb", Scenario: scene.stored, IsHotfix: scene.legacy, GithubRepo: "pingcap/tidb", GitRef: source.ref, GitHash: allowlistTestSHA}
				if scene.want == "gsa" {
					record.GithubRepo = gsaTestFork
				}
				event, err := (&devbuildsrvc{}).newDevBuildCloudEvent(record, LinuxAmd64, gitRefInfo{Ref: "refs/heads/master", BaseRef: "master", SHA: allowlistTestSHA})
				require.NoError(t, err)
				require.Equal(t, "net.pingcap.tibuild.devbuild."+source.action, event.Type())
				server, captured := newCloudEventRecordingServer(t)
				const signingKey = "unified-event-test-key"
				client, err := newTektonCloudEventClient(server.URL, signingKey, nil)
				require.NoError(t, err)
				_, result := client.Request(t.Context(), *event)
				require.True(t, ceprotocol.IsACK(result))
				wire := captured()
				var body struct {
					Tibuild map[string]string `json:"tibuild"`
				}
				require.NoError(t, json.Unmarshal(wire.body, &body))
				require.Equal(t, map[string]string{"scenario": scene.want}, body.Tibuild)
				require.Equal(t, event.Type(), wire.header.Get("ce-type"))
				require.Equal(t, "tibuild.pingcap.net/api/v2/builds/"+scene.want+"/42", wire.header.Get("ce-source"))
				require.Equal(t, "42", wire.header.Get("ce-subject"))
				require.Equal(t, scene.want, event.Extensions()["paramscenario"])
				require.Equal(t, allowlistTestSHA, event.Extensions()["paramgitrevision"])
				require.NoError(t, gh.ValidateSignature(wire.header.Get(hubSignature256Header), wire.body, []byte(signingKey)))
			})
		}
	}
}
