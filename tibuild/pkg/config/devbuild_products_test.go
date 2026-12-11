package config

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestWatcherReloadsDevBuildProducts(t *testing.T) {
	legacy := baseConfig + `
product_repo_map: {tidb: pingcap/tidb, pd: tikv/pd}
image_mirror_url_map: {gcr.io/: mirror.example.com/}
`
	path := writeTempConfig(t, legacy)
	watcher := newTestWatcher(t, path, WatcherOptions{})
	before := watcher.Get().EffectiveDevBuild()
	require.Equal(t, "pingcap/tidb", before.Products["tidb"].Repo)
	require.Equal(t, "mirror.example.com/", before.ImageMirrorURLMap["gcr.io/"])
	require.Greater(t, len(before.EditionsForProduct("tidb")), 1)

	rewriteConfig(t, path, legacy+`
devbuild:
  image_mirror_url_map: {}
  products:
    tidb:
      repo: pingcap/tidb
      editions:
        - {id: enterprise, label: Internal Enterprise, platforms: [linux/arm64], plugin_git_ref: true}
`)
	result := watcher.Reload()
	require.Equal(t, ReloadSuccess, result.Result, result.Err)
	override := []DevBuildEdition{{
		ID: "enterprise", Label: "Internal Enterprise", Platforms: []string{"linux/arm64"}, PluginGitRef: true,
	}}
	after := watcher.Get().EffectiveDevBuild()
	require.Equal(t, override, after.EditionsForProduct("tidb"))
	require.NotContains(t, after.Products, "pd")
	require.Empty(t, after.ImageMirrorURLMap)

	for _, invalid := range []string{
		"[]",
		"[{id: unsupported, label: Unsupported}]",
		"[{id: enterprise, label: ''}]",
		"[{id: community, label: Community, platforms: [windows]}]",
		"[{id: community, label: Default}, {id: community, label: Duplicate}]",
	} {
		rewriteConfig(t, path, legacy+"\ndevbuild:\n  products:\n    tidb:\n      repo: pingcap/tidb\n      editions: "+invalid+"\n")
		result := watcher.Reload()
		require.Equal(t, ReloadInvalid, result.Result, invalid)
		require.ErrorContains(t, result.Err, `devbuild.products["tidb"].editions`)
		require.Equal(t, override, watcher.Get().EffectiveDevBuild().EditionsForProduct("tidb"))
	}
}

func TestValidateScopedDevBuildRepositories(t *testing.T) {
	d := DevBuild{
		GithubRepoAllowlist: []string{"legacy/example"},
		Products: map[string]DevBuildProduct{
			"tikv": {Repositories: []string{"tikv/tikv"}, Editions: []DevBuildEdition{
				{ID: "nextgen", Label: "NextGen", Repositories: []string{"pingcap/ticse", "tidbcloud/cloud-storage-engine"}},
			}},
		},
	}
	require.NoError(t, d.Validate())
	for _, repos := range [][]string{{}, {"tikv/*"}, {"tikv/tikv", "TiKV/TiKV"}, {"tikv/tikv/extra"}} {
		product := d.Products["tikv"]
		product.Repositories = repos
		d.Products["tikv"] = product
		require.ErrorContains(t, d.Validate(), `devbuild.products["tikv"].repositories`)
	}
	product := d.Products["tikv"]
	product.Repositories = []string{"tikv/tikv"}
	product.Editions[0].Repositories = []string{}
	d.Products["tikv"] = product
	require.ErrorContains(t, d.Validate(), `devbuild.products["tikv"].editions`)
}
