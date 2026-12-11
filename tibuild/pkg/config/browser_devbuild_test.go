package config

import (
	"testing"

	"github.com/stretchr/testify/require"
)

func TestWatcherReloadsBrowserEditionOverrides(t *testing.T) {
	path := writeTempConfig(t, baseConfig)
	watcher := newTestWatcher(t, path, WatcherOptions{})
	require.Greater(t, len(watcher.Get().DevBuild.EditionsForBrowser("tidb")), 1)

	rewriteConfig(t, path, baseConfig+`
devbuild:
  browser_editions:
    tidb:
      - {id: enterprise, label: Internal Enterprise, platforms: [linux/arm64], plugin_git_ref: true}
`)
	result := watcher.Reload()
	require.Equal(t, ReloadSuccess, result.Result, result.Err)
	override := []BrowserEdition{{
		ID: "enterprise", Label: "Internal Enterprise", Platforms: []string{"linux/arm64"}, PluginGitRef: true,
	}}
	require.Equal(t, override, watcher.Get().DevBuild.EditionsForBrowser("tidb"))
	require.Equal(t, (DevBuild{}).EditionsForBrowser("pd"), watcher.Get().DevBuild.EditionsForBrowser("pd"))

	for _, invalid := range []string{
		"[]",
		"[{id: unsupported, label: Unsupported}]",
		"[{id: enterprise, label: ''}]",
		"[{id: community, label: Community, platforms: [windows]}]",
		"[{id: community, label: Default}, {id: community, label: Duplicate}]",
	} {
		rewriteConfig(t, path, baseConfig+"\ndevbuild:\n  browser_editions:\n    tidb: "+invalid+"\n")
		result := watcher.Reload()
		require.Equal(t, ReloadInvalid, result.Result, invalid)
		require.ErrorContains(t, result.Err, `devbuild.browser_editions["tidb"]`)
		require.Equal(t, override, watcher.Get().DevBuild.EditionsForBrowser("tidb"))
	}
}
