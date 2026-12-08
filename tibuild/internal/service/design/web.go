package api

import (
	"path/filepath"
	"slices"
	"strings"

	"goa.design/goa/v3/codegen"
	"goa.design/goa/v3/dsl"
	"goa.design/goa/v3/eval"
)

var _ = dsl.Service("web", func() {
	dsl.Meta("openapi:generate", "false")
	dsl.Files("//web", "index.html")
	dsl.Files("//assets/{*path}", "assets")
})

func init() {
	// The web service serves files directly to browsers and has no Go callers.
	codegen.RegisterPlugin("tibuild-web-server-only", "gen", nil, func(_ string, _ []eval.Root, files []*codegen.File) ([]*codegen.File, error) {
		return slices.DeleteFunc(files, func(file *codegen.File) bool {
			path := filepath.ToSlash(file.Path)
			return path == "gen/web/client.go" || strings.HasPrefix(path, "gen/http/web/client/")
		}), nil
	})
}
