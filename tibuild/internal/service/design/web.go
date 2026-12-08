package api

import . "goa.design/goa/v3/dsl"

var _ = Service("web", func() {
	Meta("openapi:generate", "false")
	Files("//web", "index.html")
	Files("//assets/{*path}", "assets")
})
