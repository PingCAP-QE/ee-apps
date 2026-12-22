package design

import (
	"path/filepath"
	"slices"
	"strings"

	"goa.design/goa/v3/codegen"
	"goa.design/goa/v3/eval"
)

func init() {
	// Filter Goa's generation plan before it writes files to gen/.
	codegen.RegisterPluginLast("gsa-broker-server-only", "gen", nil, func(_ string, _ []eval.Root, files []*codegen.File) ([]*codegen.File, error) {
		return slices.DeleteFunc(files, func(file *codegen.File) bool {
			name, ok := strings.CutPrefix(filepath.ToSlash(file.Path), "gen/")
			if !ok {
				return false
			}
			pkg, output, _ := strings.Cut(name, "/")
			if pkg == "http" {
				service, artifact, _ := strings.Cut(output, "/")
				return service == "cli" || strings.HasPrefix(artifact, "client/")
			}
			return output == "client.go"
		}), nil
	})
}
