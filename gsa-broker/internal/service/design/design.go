package design

import . "goa.design/goa/v3/dsl" //nolint:staticcheck // Goa DSL convention.

var _ = API("gsa-broker", func() {
	Title("GSA Broker")
	Description("Advisory fork catalog and internal source credential service.")
	Server("catalog", func() {
		Services("catalog")
		Host("internal", func() { URI("https://localhost:8444") })
	})
	Server("credential", func() {
		Services("credential")
		Host("internal", func() { URI("https://localhost:8443") })
	})
})

var advisoryFork = Type("AdvisoryFork", func() {
	Attribute("advisoryId", String)
	Attribute("repository", String)
	Attribute("openPullRequestNumbers", ArrayOf(Int))
	Required("advisoryId", "repository", "openPullRequestNumbers")
})

var invalidUpstream = Type("InvalidUpstream", func() {})
var catalogUnavailable = Type("CatalogUnavailable", func() {})

var _ = Service("catalog", func() {
	Error("invalid_upstream", invalidUpstream)
	Error("catalog_unavailable", catalogUnavailable)
	Method("list_advisory_forks", func() {
		Payload(func() {
			Attribute("upstream", String, "Upstream repository in owner~repository form.", func() {
				Pattern(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}~[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$`)
			})
			Required("upstream")
		})
		Result(func() {
			Attribute("forks", ArrayOf(advisoryFork))
			Required("forks")
		})
		HTTP(func() {
			GET("/v1/upstreams/{upstream}/advisory-forks")
			Response(StatusOK, jsonResponse)
			Response("invalid_upstream", StatusBadRequest, func() { Body(Empty) })
			Response("catalog_unavailable", StatusServiceUnavailable, func() { Body(Empty) })
		})
	})
})

func credentialFailure() {
	Attribute("error", String, func() { Meta("struct:field:name", "Code") })
	Required("error")
}

func jsonResponse() { ContentType("application/json") }

var _ = Service("credential", func() {
	Error("bad_request", credentialFailure)
	Error("unauthorized", credentialFailure)
	Error("forbidden", credentialFailure)
	Error("unavailable", credentialFailure)
	Method("exchange", func() {
		Payload(func() {
			Attribute("repo", String, "Source fork repository.", func() { MinLength(1) })
			Attribute("relay_token", String, "Relay Kubernetes proof with Bearer scheme.")
			Attribute("caller_token", String, "Original workload's Kubernetes proof.")
			Required("repo")
		})
		Result(func() {
			Attribute("token", String)
			Attribute("source", String, func() { Enum("gsa") })
			Required("token", "source")
		})
		HTTP(func() {
			POST("/v1/source-credential")
			Header("relay_token:Authorization")
			Header("caller_token:X-GSA-Caller-Token")
			Response(StatusOK, jsonResponse)
			Response("bad_request", StatusBadRequest, jsonResponse)
			Response("unauthorized", StatusUnauthorized, jsonResponse)
			Response("forbidden", StatusForbidden, jsonResponse)
			Response("unavailable", StatusServiceUnavailable, jsonResponse)
		})
	})
	Method("health", func() {
		Result(func() {
			Attribute("status", String)
			Required("status")
		})
		HTTP(func() {
			GET("/healthz")
			Response(StatusOK, jsonResponse)
		})
	})
})
