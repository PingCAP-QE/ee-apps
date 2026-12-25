package api

import (
	. "goa.design/goa/v3/dsl"
	_ "goa.design/plugins/v3/zerologger"

	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

var _ = API("tibuild", func() {
	Title("TiBuild API")
	Description("TiBuild API")
	Version("2.0.0")
	Contact(func() {
		Name("Flare Zuo")
		Email("wuhui.zuo@pingcap.com")
		URL("https://github.com/wuhuizuo")
	})
	Server("tibuild", func() {
		Host("development", func() {
			URI("http://localhost:8080")
		})
		Host("product", func() {
			URI("http://0.0.0.0:8080")
		})
	})

	HTTP(func() {
		// Add prefix to all API paths
		Path("/api/v2")
	})
})

var _ = Service("artifact", func() {
	Description("The artifact service provides operations to manage artifacts.")
	Error("BadRequest", HTTPError, "Bad Request")
	Error("NotFound", HTTPError, "Not Found")
	Error("InternalServerError", HTTPError, "Internal Server Error")
	HTTP(func() {
		Path("/artifact")
	})
	Method("syncImage", func() {
		Description("Sync hotfix image to dockerhub asynchronously")
		Payload(ImageSyncRequest)
		Result(ImageSyncTask)

		HTTP(func() {
			POST("/sync-images")
			Response(StatusAccepted)
			Response("BadRequest", StatusBadRequest)
			Response("InternalServerError", StatusInternalServerError)
		})
	})
	Method("getImageSyncTask", func() {
		Description("Get the status of an image sync task")
		Payload(func() {
			Attribute("id", Int, "ID of the image sync task", func() {
				Example(1)
			})
			Required("id")
		})
		Result(ImageSyncTask)

		HTTP(func() {
			GET("/sync-images/{id}")
			Response(StatusOK)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})
	Method("listImageSyncTasks", func() {
		Description("List image sync tasks with pagination and status filter")
		Payload(func() {
			Attribute("page", Int, "The page number of items", func() {
				Default(1)
			})
			Attribute("pageSize", Int, "Page size", func() {
				Default(30)
			})
			Attribute("status", String, "Filter by task status (PENDING, PROCESSING, SUCCEEDED, FAILED)", func() {
				Enum("PENDING", "PROCESSING", "SUCCEEDED", "FAILED")
			})
			Attribute("sort", String, "What to sort results by", func() {
				Enum("createdAt", "updatedAt")
				Default("createdAt")
			})
			Attribute("direction", String, "The direction of the sort", func() {
				Enum("asc", "desc")
				Default("desc")
			})
		})
		Result(ArrayOf(ImageSyncTask), "List of image sync tasks")
		HTTP(func() {
			GET("/sync-images")
			Param("page")
			Param("pageSize")
			Param("status")
			Param("sort")
			Param("direction")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("InternalServerError", StatusInternalServerError)
		})
	})
})

const (
	devbuildPath      = "/devbuilds"
	scenarioBuildPath = "/builds/{scenario}"
)

var _ = Service("devbuild", func() {
	Description("The devbuild service provides operations to manage dev builds.")
	Error("BadRequest", DevBuildBadRequestError, "Bad Request")
	Error("Unauthorized", DevBuildUnauthorizedError, "Unauthorized")
	Error("Forbidden", DevBuildForbiddenError, "Forbidden")
	Error("NotFound", DevBuildNotFoundError, "Not Found")
	Error("InternalServerError", DevBuildInternalServerError, "Internal Server Error")
	Method("list", func() {
		Description("List devbuild with pagination support")
		Payload(func() { devbuildListPayload(false) })
		Result(ArrayOf(DevBuild), "List of dev builds")
		HTTP(func() {
			GET(devbuildPath)
			Param("page")
			Param("pageSize")
			Param("hotfix")
			Param("scenario")
			Param("sort")
			Param("direction")
			Param("createdBy")
			Param("scope")
			Param("status")
			Param("product")
			Param("q")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("capabilities", func() {
		Description("List the configured DevBuild products, supported editions, and their constraints")
		Result(DevBuildCapabilities)
		HTTP(func() {
			GET(devbuildPath + "/capabilities")
			Response(StatusOK)
		})
	})

	Method("create", func() {
		Description("Create and trigger devbuild")
		Payload(devbuildCreatePayload)
		Result(DevBuild)
		HTTP(func() {
			POST(devbuildPath)
			Param("dryrun")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("get", func() {
		Description("Get devbuild")
		Payload(func() {
			Attribute("id", Int, "ID of build", func() {
				Example(1)
			})
			Required("id")
		})
		Result(DevBuild)
		HTTP(func() {
			GET(devbuildPath + "/{id}")
			Response(StatusOK)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("listByScenario", func() {
		Description("List builds in the scenario selected by the path.")
		Payload(func() { devbuildListPayload(true) })
		Result(ArrayOf(DevBuild))
		HTTP(func() {
			GET(scenarioBuildPath)
			Param("page")
			Param("pageSize")
			Param("sort")
			Param("direction")
			Param("createdBy")
			Param("scope")
			Param("status")
			Param("product")
			Param("q")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("createByScenario", func() {
		Description("Create and trigger a build in the scenario selected by the path.")
		Payload(func() {
			devbuildCreatePayload()
			buildScenarioAttribute()
		})
		Result(DevBuild)
		HTTP(func() {
			POST(scenarioBuildPath)
			Param("dryrun")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("getByScenario", func() {
		Description("Get a build by ID within the scenario selected by the path.")
		Payload(func() {
			buildScenarioAttribute()
			Attribute("id", Int, "ID of build", func() {
				Example(1)
			})
			Required("id")
		})
		Result(DevBuild)
		HTTP(func() {
			GET(scenarioBuildPath + "/{id}")
			Response(StatusOK)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("rerun", func() {
		Description("Rerun devbuild")
		Payload(func() {
			Attribute("id", Int, "ID of build", func() {
				Example(1)
			})
			Attribute("dryrun", Boolean, "Dry run", func() {
				Default(false)
			})
			Required("id")
		})
		Result(DevBuild)
		HTTP(func() {
			POST(devbuildPath + "/{id}/rerun")
			Param("dryrun")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("rerunRefresh", func() {
		Description("Rebuild the recorded refresh SHA with official branch delivery")
		Payload(func() {
			Attribute("id", Int, "ID of build", func() {
				Example(1)
			})
			Required("id")
		})
		Result(DevBuild)
		HTTP(func() {
			POST("/builds/refresh/{id}/rerun")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Unauthorized", StatusUnauthorized)
			Response("Forbidden", StatusForbidden)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})
})

func buildScenarioAttribute() {
	Attribute("scenario", String, "Build scenario selected by the path", func() {
		Enum(config.ScenarioDev, config.ScenarioGSA, config.ScenarioHotfix, config.ScenarioRefresh)
	})
	Required("scenario")
}

func devbuildListPayload(byScenario bool) {
	Attribute("page", Int, "The page number of items", func() {
		Default(1)
	})
	Attribute("pageSize", Int, "Page size", func() {
		Default(30)
	})
	if byScenario {
		buildScenarioAttribute()
	} else {
		Attribute("hotfix", Boolean, "Filter hotfix", func() {
			Default(false)
		})
		Attribute("scenario", String, "Build scenario; replaces the legacy hotfix filter", func() {
			Enum("dev", "hotfix", "gsa", "refresh")
		})
	}
	Attribute("sort", String, "What to sort results by", func() {
		Enum("createdAt", "updatedAt")
		Default("createdAt")
	})
	Attribute("direction", String, "The direction of the sort", func() {
		Enum("asc", "desc")
		Default("desc")
	})
	Attribute("createdBy", String, "Filter created by")
	Attribute("scope", String, "Filter builds by the authenticated owner", func() {
		Enum("all", "mine")
		Default("all")
	})
	Attribute("status", BuildStatus, "Filter by build status")
	Attribute("product", String, "Filter by product")
	Attribute("q", String, "Search by build ID, Git ref, or creator")
}

func devbuildCreatePayload() {
	Attribute("createdBy", String, "Creator of build for legacy machine clients", func() {
		Format(FormatEmail)
	})
	Attribute("request", DevBuildSpec, "Build to create, only spec field is required, others are ignored", func() {
		Required("product", "edition", "gitRef")
	})
	Attribute("dryrun", Boolean, "Dry run", func() {
		Default(false)
	})
	Required("request")
}

var _ = Service("hotfix", func() {
	Description("The hotfix service provides operations to manage hotfix git tags.")
	// Each status needs its own Go type: Goa derives the HTTP status from the
	// type's GoaErrorName(), so declaring one type under several error names
	// collapses them all onto whichever name was registered first.
	Error("BadRequest", HTTPError, "Bad Request")
	Error("Forbidden", HTTPErrorForbidden, "Forbidden")
	Error("InternalServerError", HTTPErrorInternalServerError, "Internal Server Error")
	HTTP(func() {
		Path("/hotfix")
	})
	Method("bump-tag-for-tidbx", func() {
		Description("Create a hot fix git tag for a GitHub repository")
		Payload(func() {
			Attribute("repo", String, "Full name of GitHub repository (e.g., 'owner/repo')", func() {
				Example("pingcap/tidb")
			})
			Attribute("branch", String, "Branch name of the GitHub repo", func() {
				Example("release-8.5")
			})
			Attribute("commit", String, "Short or full git commit SHA", func() {
				Example("abc123def456")
			})
			Attribute("author", String, "The email who requested to create the git tag", func() {
				Example("abc@test.com")
			})
			Attribute("meta", TiDBxBumpTagMeta, "meta data for the bumping context")
			Required("repo", "author")
		})
		Result(HotfixTagResult)
		HTTP(func() {
			POST("/bump-tag-for-tidbx")
			POST("/tidbx/bump-tag")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Forbidden", StatusForbidden)
			Response("InternalServerError", StatusInternalServerError)
		})
	})
	Method("query-tag-of-tidbx", func() {
		Description("Query tag info of tidbx repo")
		Payload(func() {
			Attribute("repo", String, "Full name of GitHub repository (e.g., 'owner/repo')", func() {
				Example("pingcap/tidb")
			})
			Attribute("tag", String, "Tag name of the GitHub repo", func() {
				Example("v26.3.1-nextgen")
			})
			Required("repo", "tag")
		})
		Result(HotfixTagResult)
		HTTP(func() {
			GET("/tidbx/tag")
			Param("repo")
			Param("tag")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Forbidden", StatusForbidden)
			Response("InternalServerError", StatusInternalServerError)
		})
	})
})

var ImageSyncRequest = Type("ImageSyncRequest", func() {
	Attribute("source", String)
	Attribute("target", String)
	Required("source", "target")
})

var ImageSyncTask = Type("ImageSyncTask", func() {
	Attribute("id", Int)
	Attribute("source", String)
	Attribute("target", String)
	Attribute("status", String)
	Attribute("errorMessage", String)
	Attribute("createdAt", String, func() {
		Format(FormatDateTime)
	})
	Attribute("updatedAt", String, func() {
		Format(FormatDateTime)
	})
	Required("id", "source", "target", "status", "createdAt", "updatedAt")
})

var DevBuild = Type("DevBuild", func() {
	Attribute("id", Int)
	Attribute("meta", DevBuildMeta)
	Attribute("spec", DevBuildSpec)
	Attribute("status", DevBuildStatus)
	Attribute("permissions", DevBuildPermissions)
	Required("id", "meta", "spec", "status")
})

var DevBuildPermissions = Type("DevBuildPermissions", func() {
	Attribute("canRerun", Boolean)
	Required("canRerun")
})

var DevBuildCapabilities = Type("DevBuildCapabilities", func() {
	Attribute("products", ArrayOf(DevBuildProductCapability))
	Attribute("pipelineEngines", ArrayOf(String))
	Attribute("defaultPipelineEngine", String)
	Required("products", "pipelineEngines", "defaultPipelineEngine")
})

var DevBuildProductCapability = Type("DevBuildProductCapability", func() {
	Attribute("id", String)
	Attribute("label", String)
	Attribute("editions", ArrayOf(String))
	Attribute("editionLabels", MapOf(String, String), "Display labels keyed by edition ID")
	Attribute("platforms", ArrayOf(String))
	Attribute("editionPlatforms", MapOf(String, ArrayOf(String)), "Platforms available for editions with narrower platform support")
	Attribute("editionRepositories", MapOf(String, ArrayOf(String)), "Source repositories that replace the product list for an edition, default first")
	Attribute("defaultEdition", String)
	Attribute("defaultPlatform", String)
	Attribute("defaultRepository", String)
	Attribute("repositories", ArrayOf(String), "Product source repositories in default-first order")
	Attribute("pluginEditions", ArrayOf(String))
	Attribute("builderImages", ArrayOf(DevBuildBuilderImage))
	Required("id", "label", "editions", "platforms", "defaultEdition", "defaultPlatform")
})

var DevBuildBuilderImage = Type("DevBuildBuilderImage", func() {
	Attribute("image", String)
	Attribute("platforms", ArrayOf(String))
	Required("image", "platforms")
})

var DevBuildMeta = Type("DevBuildMeta", func() {
	Attribute("createdBy", String, func() {
		Format(FormatEmail)
	})
	Attribute("createdAt", String, func() {
		Format(FormatDateTime)
	})
	Attribute("updatedAt", String, func() {
		Format(FormatDateTime)
	})
	Required("createdAt", "createdBy", "updatedAt")
})

var DevBuildSpec = Type("DevBuildSpec", func() {
	Attribute("buildEnv", String)
	Attribute("builderImg", String)
	Attribute("edition", String, func() {
		ids := config.DevBuildEditionIDs()
		values := make([]any, len(ids))
		for i, id := range ids {
			values[i] = id
		}
		Enum(values...)
	})
	Attribute("platform", String, func() {
		Default("linux")
		Enum("all", "linux", "darwin", "linux/amd64", "linux/arm64", "darwin/amd64", "darwin/arm64")
	})
	Attribute("features", String, func() {
		Description("[Deprecated] use buildEnv for custom features")
	})
	Attribute("gitRef", String)
	Attribute("gitHash", String)
	Attribute("githubRepo", String)
	Attribute("scenario", String, "Build scenario", func() {
		Enum("dev", "hotfix", "gsa", "refresh")
	})
	Attribute("isHotfix", Boolean, "Deprecated compatibility input; use scenario instead")
	Attribute("isPushGCR", Boolean)
	Attribute("pipelineEngine", String, func() {
		Enum("jenkins", "tekton")
	})
	Attribute("pluginGitRef", String)
	Attribute("product", String, func() {
		Enum(
			"dm",                                       // from pingcap/tiflow repo.
			"enterprise-plugin",                        // from pingcap-inc/enterprise-plugin repo.
			"ng-monitoring",                            // from pingcap/ng-monitoring repo.
			"pd",                                       // from tikv/pd repo.
			"ticdc",                                    // from pingcap/tiflow or pingcap/ticdc repo.
			"ticdc-newarch",                            // from pingcap/ticdc repo.
			"tici",                                     // from pingcap-inc/tici repo.
			"tidb", "br", "dumpling", "tidb-lightning", // from pingcap/tidb repo.
			"tidb-binlog", "drainer", "pump", // from pingcap/tidb-binlog repo.
			"tidb-dashboard",                                                                  // from pingcap/tidb-dashboard repo.
			"tidb-operator",                                                                   // from pingcap/tidb-operator repo.
			"tidb-tools",                                                                      // from pingcap/tidb-tools repo.
			"tiflash",                                                                         // from pingcap/tiflash repo.
			"tikv",                                                                            // from tikv/tikv repo.
			"tiproxy",                                                                         // from pingcap/tiproxy repo.
			"tidb-cse", "pd-cse", "tidb-operator-cse", "cassandra-on-mysql", "qdrant-on-tidb", // Serverless components.
		)
	})
	Attribute("productBaseImg", String)
	Attribute("productDockerfile", String)
	Attribute("targetImg", String)
	Attribute("version", String)
})

var DevBuildStatus = Type("DevBuildStatus", func() {
	Attribute("buildReport", BuildReport)
	Attribute("errMsg", String)
	Attribute("pipelineStartAt", String, func() {
		Format(FormatDateTime)
	})
	Attribute("pipelineEndAt", String, func() {
		Format(FormatDateTime)
	})
	Attribute("pipelineViewURLs", ArrayOf(String, func() { Format(FormatURI) }))
	Attribute("status", BuildStatus)
	Attribute("tektonStatus", TektonStatus)

	Required("status")
})

var BuildReport = Type("BuildReport", func() {
	Attribute("binaries", ArrayOf(BinArtifact))
	Attribute("gitHash", String, func() { MaxLength(40) })
	Attribute("images", ArrayOf(ImageArtifact))
	Attribute("pluginGitHash", String, func() { MaxLength(40) })
	Attribute("printedVersion", String)
})

var BinArtifact = Type("BinArtifact", func() {
	Attribute("approvalURL", String, "Prefilled request form for this binary", func() { Format(FormatURI) })
	Attribute("component", String)
	Attribute("ociFile", OciFile)
	Attribute("platform", String)
	Attribute("sha256OCIFile", OciFile)
	Attribute("sha256URL", String, func() { Format(FormatURI) })
	Attribute("url", String, func() { Format(FormatURI) })
})

var OciFile = Type("OciFile", func() {
	Attribute("file", String)
	Attribute("repo", String)
	Attribute("tag", String)
	Required("file", "repo", "tag")
})

var ImageArtifact = Type("ImageArtifact", func() {
	Attribute("syncURL", String, "Image sync form for this image reference", func() { Format(FormatURI) })
	Attribute("platform", String)
	Attribute("url", String)
	Attribute("internalURL", String)
	Required("platform", "url")
})

var TektonStatus = Type("TektonStatus", func() {
	Attribute("pipelines", ArrayOf(TektonPipeline))
	Attribute("triggersEventIDs", ArrayOf(String, func() { Format(FormatUUID) }))
	Required("pipelines")
})

var TektonPipeline = Type("TektonPipeline", func() {
	Attribute("name", String)
	Attribute("namespace", String)
	Attribute("status", TektonPipelineRunStatus)
	Attribute("startAt", String, func() { Format(FormatDateTime) })
	Attribute("endAt", String, func() { Format(FormatDateTime) })
	Attribute("images", ArrayOf(ImageArtifact))
	Attribute("ociArtifacts", ArrayOf(OciArtifact))
	Attribute("platform", String)
	Attribute("url", String, func() { Format(FormatURI) })

	Required("name", "namespace", "status")
})

var OciArtifact = Type("OciArtifact", func() {
	Attribute("files", ArrayOf(String))
	Attribute("repo", String)
	Attribute("tag", String)
	Required("files", "repo", "tag")
})

var BuildStatus = Type("BuildStatus", String, func() {
	Enum("PENDING", "PROCESSING", "ABORTED", "SUCCESS", "FAILURE", "ERROR")
})

var TektonPipelineRunStatus = Type("TektonPipelineRunStatus", String, func() {
	Enum("Started", "Running", "Succeeded", "Failed", "Cancelled", "Skipped", "TimedOut", "ExceededNodeResources")
})

var HTTPError = Type("HTTPError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

// HTTPErrorForbidden is the body of a request the hot-fix policy rejects. It is
// a distinct Go type from HTTPError so the transport keeps the 403 status.
var HTTPErrorForbidden = Type("HTTPErrorForbidden", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

// HTTPErrorInternalServerError is the body of a failure that is not the caller's
// fault. Separate type for the same reason as HTTPErrorForbidden.
var HTTPErrorInternalServerError = Type("HTTPErrorInternalServerError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var DevBuildBadRequestError = Type("DevBuildBadRequestError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Attribute("field", String, "Input field associated with this validation error")
	Required("code", "message")
})

var DevBuildUnauthorizedError = Type("DevBuildUnauthorizedError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var DevBuildForbiddenError = Type("DevBuildForbiddenError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var DevBuildNotFoundError = Type("DevBuildNotFoundError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var DevBuildInternalServerError = Type("DevBuildInternalServerError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var CloudEvent = Type("CloudEvent", func() {
	Attribute("id", String, "Unique identifier for the event", func() {
		Example("f81d4fae-7dec-11d0-a765-00a0c91e6bf6")
	})
	Attribute("source", String, "Identifies the context in which an event happened", func() {
		Example("/jenkins/build")
	})
	Attribute("type", String, "Describes the type of event related to the originating occurrence", func() {
		Example("com.pingcap.build.complete")
	})
	Attribute("datacontenttype", String, "Content type of the data value")
	Attribute("specversion", String, "The version of the CloudEvents specification which the event uses", func() {
		Example("1.0")
	})
	Attribute("dataschema", String, "Identifies the schema that data adheres to", func() {
		Example("https://example.com/registry/schemas/build-event.json")
	})
	Attribute("subject", String, "Describes the subject of the event in the context of the event producer", func() {
		Example("tidb-build-123")
	})
	Attribute("time", String, "Timestamp of when the occurrence happened", func() {
		Format(FormatDateTime)
		Example("2022-10-01T12:00:00Z")
	})
	Attribute("data", Any, "Event payload", func() {
		Example(map[string]any{
			"buildId":  "123",
			"status":   "success",
			"version":  "v6.1.0",
			"duration": 3600,
		})
	})
})

var HotfixTagResult = Type("HotfixTagResult", func() {
	Attribute("repo", String, "Full name of GitHub repository", func() {
		Example("pingcap/tidb")
	})
	Attribute("commit", String, "The commit tag created on", func() {
		Example("abc123def456789")
	})
	Attribute("tag", String, "Git tag name", func() {
		Example("v8.5.4-nextgen.202510.10")
	})
	Attribute("author", String, "The email who requested to create the git tag", func() {
		Example("abc@test.com")
	})
	Attribute("meta", TiDBxBumpTagMeta, "meta data")
	Required("repo", "commit", "tag")
})

var TiDBxBumpTagMeta = Type("TiDBxBumpTagMeta", func() {
	Attribute("unified_release", Boolean, "Set by the unified release flow when this request creates the first GA tag of a version series (vYY.M.0). Required for that first tag; patch releases leave it unset.", func() {
		Meta("struct:tag:json", "unified_release,omitempty")
	})
	Attribute("ops_req", func() {
		Description("Ops request ids of the caller. release_id, change_id, step_key and execution_id are all optional and independent.")
		Attribute("applicant", String, func() {
			Example("tidb")
			Meta("struct:tag:json", "applicant,omitempty")
		})
		Attribute("release_id", String, func() {
			Example("r1")
			Meta("struct:tag:json", "release_id,omitempty")
		})
		Attribute("change_id", String, func() {
			Example("c1")
			Meta("struct:tag:json", "change_id,omitempty")
		})
		Attribute("step_key", String, "Optional UUID of the ops step that requested the tag", func() {
			Example("00000000-0000-4000-8000-000000000001")
			Meta("struct:tag:json", "step_key,omitempty")
		})
		Attribute("execution_id", String, "Optional UUID of the ops execution that requested the tag", func() {
			Example("5b022051-d3ab-4644-ba9f-b0001bbce33c")
			Meta("struct:tag:json", "execution_id,omitempty")
		})
		Meta("struct:tag:json", "ops_req,omitempty")
	})
})

var TiUPFaultError = Type("TiUPFaultError", func() {
	Description("Fault envelope of the legacy publisher.")
	Attribute("name", String, func() { Meta("struct:tag:json", "name") })
	Attribute("id", String, func() { Meta("struct:tag:json", "id,omitempty") })
	Attribute("message", String, func() { Meta("struct:tag:json", "message") })
	Attribute("temporary", Boolean, func() {
		Default(false)
		Meta("struct:tag:json", "temporary")
	})
	Attribute("timeout", Boolean, func() {
		Default(false)
		Meta("struct:tag:json", "timeout")
	})
	Attribute("fault", Boolean, func() {
		Default(true)
		Meta("struct:tag:json", "fault")
	})
	Required("name", "message")
})

var TiUPMirrorEnum = func() {
	Description("`staging` is http://tiup.pingcap.net:8988, `prod` is http://tiup.pingcap.net:8987.")
	Enum("staging", "prod")
	Default("staging")
}

var TiUPRequestState = Type("TiUPRequestState", String, func() {
	Description("Legacy state of one publish request.")
	Enum("queued", "processing", "success", "failed", "canceled")
})

var TiUPFromHTTP = Type("TiUPFromHTTP", func() {
	Attribute("url", String, func() { Meta("struct:tag:json", "url,omitempty") })
})

var TiUPFromOCI = Type("TiUPFromOCI", func() {
	Attribute("repo", String, func() { Meta("struct:tag:json", "repo,omitempty") })
	Attribute("tag", String, func() { Meta("struct:tag:json", "tag,omitempty") })
	Attribute("file", String, func() { Meta("struct:tag:json", "file,omitempty") })
})

var TiUPFrom = Type("TiUPFrom", func() {
	Description("Source of the package: a direct HTTP URL or an OCI layer.")
	Attribute("type", String, func() {
		Enum("http", "oci")
		Meta("struct:tag:json", "type,omitempty")
	})
	Attribute("http", TiUPFromHTTP, func() { Meta("struct:tag:json", "http,omitempty") })
	Attribute("oci", TiUPFromOCI, func() { Meta("struct:tag:json", "oci,omitempty") })
	Required("type")
})

var TiUPPublishInfo = Type("TiUPPublishInfo", func() {
	Attribute("name", String, func() { Meta("struct:tag:json", "name,omitempty") })
	Attribute("os", String, func() { Meta("struct:tag:json", "os,omitempty") })
	Attribute("arch", String, func() { Meta("struct:tag:json", "arch,omitempty") })
	Attribute("version", String, func() { Meta("struct:tag:json", "version,omitempty") })
	Attribute("description", String, func() { Meta("struct:tag:json", "description,omitempty") })
	Attribute("entry_point", String, func() { Meta("struct:tag:json", "entry_point,omitempty") })
	Attribute("standalone", Boolean, func() { Meta("struct:tag:json", "standalone,omitempty") })
	Required("name", "os", "arch", "version", "entry_point")
})

var TiUPPublishRequest = Type("TiUPPublishRequest", func() {
	Attribute("from", TiUPFrom, func() { Meta("struct:tag:json", "from,omitempty") })
	Attribute("publish", TiUPPublishInfo, func() { Meta("struct:tag:json", "publish,omitempty") })
	Attribute("tiup_mirror", String, func() {
		TiUPMirrorEnum()
		Meta("struct:tag:json", "tiup_mirror,omitempty")
	})
	Required("from", "publish")
})

var _ = Service("publish", func() {
	Description("The publish service plans artifact publications and tracks their per-target steps.")
	// One type per status: the HTTP encoder picks the status from the error
	// name, and Goa derives the name from the type, so sharing a type would
	// collapse every failure into one status.
	Error("BadRequest", PublishBadRequestError, "Bad Request")
	Error("Conflict", PublishConflictError, "Conflict")
	Error("NotFound", PublishNotFoundError, "Not Found")
	Error("BadGateway", PublishBadGatewayError, "The artifact registry could not be queried")
	Error("InternalServerError", PublishInternalServerError, "Internal Server Error")
	Error("fault", TiUPFaultError, "Internal fault")
	HTTP(func() {
		Path("/publish")
	})

	Method("publishImages", func() {
		Description("Plan the delivery of an image and enqueue one step per destination registry.")
		Payload(func() {
			Attribute("artifactUrl", String, "Image reference, for example us-docker.pkg.dev/hub/pingcap/ticdc/image:v8.5.0")
			Attribute("image", String, "Alias of artifactUrl; keeps the Tekton task parameter name working")
		})
		Result(PublishUnit)
		HTTP(func() {
			POST("/images")
			Response(StatusAccepted)
			Response("BadRequest", StatusBadRequest)
			Response("BadGateway", StatusBadGateway)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("getUnit", func() {
		Description("Get a publication unit and its steps.")
		Payload(func() {
			Attribute("id", String, "Unit id")
			Required("id")
		})
		Result(PublishUnit)
		HTTP(func() {
			GET("/units/{id}")
			Response(StatusOK)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("listUnits", func() {
		Description("List publication units, newest first.")
		Payload(func() {
			Attribute("status", String, "Filter by unit state", func() {
				Enum("queued", "running", "succeeded", "partial", "failed", "canceled")
			})
			Attribute("kind", String, "Filter by publication kind")
			Attribute("limit", Int, "Maximum number of units", func() {
				Default(20)
			})
		})
		Result(ArrayOf(PublishUnit), "Matching units, newest first")
		HTTP(func() {
			GET("/units")
			Param("status")
			Param("kind")
			Param("limit")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("retryUnit", func() {
		Description("Retry the failed steps of a unit. Succeeded steps are left untouched.")
		Payload(func() {
			Attribute("id", String, "Unit id")
			Required("id")
		})
		Result(PublishUnit)
		HTTP(func() {
			POST("/units/{id}/retry")
			Response(StatusAccepted)
			Response("BadRequest", StatusBadRequest)
			Response("NotFound", StatusNotFound)
			Response("InternalServerError", StatusInternalServerError)
		})
	})

	Method("deliveryByRules", func() {
		Description("Publish an artifact to every mirror the delivery rules select.")
		Payload(func() {
			Attribute("artifact_url", String, func() {
				Description("Full OCI reference of the pushed artifact, including the tag.")
				Meta("struct:tag:json", "artifact_url")
			})
			Required("artifact_url")
		})
		Result(ArrayOf(String))
		HTTP(func() {
			POST("/tiup/delivery-by-rules")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Conflict", StatusConflict)
			Response("fault", StatusInternalServerError)
		})
	})

	Method("requestToPublish", func() {
		Description("Publish an artifact to one explicit mirror.")
		Payload(func() {
			Attribute("artifact_url", String, func() { Meta("struct:tag:json", "artifact_url") })
			Attribute("tiup_mirror", String, func() {
				TiUPMirrorEnum()
				Meta("struct:tag:json", "tiup_mirror")
			})
			Attribute("version", String, func() {
				Description("Force the published version instead of the artifact's own.")
				Meta("struct:tag:json", "version,omitempty")
			})
			Required("artifact_url", "tiup_mirror")
		})
		Result(ArrayOf(String))
		HTTP(func() {
			POST("/tiup/publish-request")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Conflict", StatusConflict)
			Response("fault", StatusInternalServerError)
		})
	})

	Method("requestToPublishSingle", func() {
		Description("Publish one package from a tarball URL.")
		Payload(TiUPPublishRequest)
		Result(String)
		HTTP(func() {
			POST("/tiup/publish-request-single")
			Response(StatusOK)
			Response("BadRequest", StatusBadRequest)
			Response("Conflict", StatusConflict)
			Response("fault", StatusInternalServerError)
		})
	})

	Method("queryPublishingStatus", func() {
		Description("Legacy status lookup; accepts a unit id or a step id.")
		Payload(func() {
			Attribute("request_id", String, func() {
				Meta("struct:tag:json", "request_id")
			})
			Required("request_id")
		})
		Result(TiUPRequestState)
		HTTP(func() {
			GET("/tiup/publish-request/{request_id}")
			Response(StatusOK)
			Response("fault", StatusInternalServerError)
		})
	})

})

var PublishUnit = Type("PublishUnit", func() {
	Description("One publication intent and the state of every destination.")
	Attribute("id", String, "Unit id; this is the request id returned to callers")
	Attribute("kind", String, "Publication kind, for example image_copy")
	Attribute("artifactUrl", String, "Source artifact reference")
	Attribute("digest", String, "Source digest pinned at planning time")
	Attribute("state", PublishState, "Aggregated state of the steps")
	Attribute("requestedBy", String, "Caller identity, when known")
	Attribute("createdAt", String, func() { Format(FormatDateTime) })
	Attribute("finishedAt", String, func() { Format(FormatDateTime) })
	Attribute("steps", ArrayOf(PublishStep))
	Required("id", "kind", "artifactUrl", "state")
})

var PublishStep = Type("PublishStep", func() {
	Description("One destination of a publication unit.")
	Attribute("id", String, "Step id")
	Attribute("unitId", String, "Owning unit id")
	Attribute("target", String, "Claim shard: registry host, or mirror name for TiUP")
	Attribute("dest", String, "Destination repository inside the target")
	Attribute("dependsOn", String, "Previous step of the same unit, when ordered")
	Attribute("state", PublishStepState, "Step state")
	Attribute("attempts", Int, "Claim attempts")
	Attribute("lastError", String, "Last failure message")
	Attribute("payload", Any, "Full execution parameters")
	Attribute("result", Any, "Execution outcome, when the step finished")
	Attribute("createdAt", String, func() { Format(FormatDateTime) })
	Attribute("startedAt", String, func() { Format(FormatDateTime) })
	Attribute("finishedAt", String, func() { Format(FormatDateTime) })
	Required("id", "unitId", "target", "state")
})

var PublishState = Type("PublishState", String, func() {
	Enum("queued", "running", "succeeded", "partial", "failed", "canceled")
})

var PublishStepState = Type("PublishStepState", String, func() {
	Enum("blocked", "pending", "claimed", "succeeded", "failed", "skipped")
})

var PublishBadRequestError = Type("PublishBadRequestError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var PublishConflictError = Type("PublishConflictError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Attribute("version", String)
	Attribute("existingDigest", String)
	Attribute("newDigest", String)
	Attribute("existingUnitId", String)
	Required("code", "message")
})

var PublishNotFoundError = Type("PublishNotFoundError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var PublishBadGatewayError = Type("PublishBadGatewayError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var PublishInternalServerError = Type("PublishInternalServerError", func() {
	Attribute("code", Int)
	Attribute("message", String)
	Required("code", "message")
})

var _ = Service("tidbcloud", func() {
	Description("The tidbcloud service integrates TiBuild with the TiDB Cloud ops platform and TCMS.")
	HTTP(func() {
		Path("/tidbcloud")
	})

	Method("update-component-version-in-cloudconfig", func() {
		Description("Update the component version in the TiDB Cloud ops config.")
		Payload(func() {
			Attribute("stage", String, "env stage", func() {
				Example("prod")
			})
			Attribute("image", String, "container image with tag", func() {
				Example("xxx.com/component:v26.3.1-nextgen")
			})
			Required("stage", "image")
		})
		Result(func() {
			Attribute("stage", String)
			Attribute("tickets", ArrayOf(TidbcloudOpsTicket))
			Required("stage", "tickets")
		})
		HTTP(func() {
			POST("/devops/cloudconfig/versions/component")
			Response(StatusOK)
		})
	})

	Method("add-tidbx-image-tag-in-tcms", func() {
		Description("Record a TiDB-X component image build in TCMS.")
		Payload(func() {
			Attribute("image", String, "container image with tag", func() {
				Example("xxx.com/component:v26.3.1-nextgen")
			})
			Attribute("github", func() { // Read from the image labels when omitted.
				Description("git informations")
				Attribute("full_repo", String, "full github repo name", func() {
					Example("pingcap/tidb")
				})
				Attribute("ref", String, "git ref", func() {
					Example("refs/heads/master")
				})
				Attribute("commit_sha", String, "full commit SHA", func() {
					MinLength(40)
					MaxLength(40)
					Example("031069dfc0c70e839d996c9e1cf3d34930fc662f")
				})
				Required("full_repo", "commit_sha")
			})
			Required("image")
		})
		Result(func() {
			Attribute("repo", String, "github full repo", func() {
				Meta("struct:tag:json", "repo,omitempty")
				Example("pingcap/tidb")
			})
			Attribute("branch", String, "github branch or tag name", func() {
				Meta("struct:tag:json", "branch,omitempty")
				Example("v26.3.1")
			})
			Attribute("sha", String, "github commit sha in the repo", func() {
				Meta("struct:tag:json", "sha,omitempty")
				Example("031069dfc0c70e839d996c9e1cf3d34930fc662f")
			})
			Attribute("imageTag", String, "image tag", func() {
				Meta("struct:tag:json", "imageTag,omitempty")
				Example("v26.3.1-nextgen")
			})
			Attribute("commitTitle", String, "commit message title of the built commit, read from the image labels", func() {
				Meta("struct:tag:json", "commitTitle,omitempty")
				MaxLength(255)
				Example("fix: keep the publish lane moving")
			})
			Attribute("commitTime", String, "commit time of the built commit in RFC 3339, read from the image labels", func() {
				Meta("struct:tag:json", "commitTime,omitempty")
				Example("2026-11-02T10:00:00+08:00")
			})
		})
		HTTP(func() {
			POST("/tidbx-component-image-builds")
			Response(StatusOK)
		})
	})

	Method("request-sync-kernel-image", func() {
		Description("Request to sync kernel images via the ops platform kernel image build callback.")
		Payload(func() {
			Attribute("stage", String, "env stage", func() {
				Enum("dev", "prod")
				Example("dev")
			})
			Attribute("images", ArrayOf(String, func() {
				Pattern("^[a-zA-Z0-9][a-zA-Z0-9._/-]*:[a-zA-Z0-9][a-zA-Z0-9._-]*$")
				Example("us.gcr.io/pingcap-public/tidbx/tikv:v8.5.4-nextgen.202510.31")
			}), "the source container images with tag, built from the same repo commit")
			Required("stage", "images")
		})
		Result(String, "request sync result message")
		HTTP(func() {
			POST("/sync-kernel-images")
			Response(StatusOK)
		})
	})
})

var TidbcloudOpsTicket = Type("TidbcloudOpsTicket", func() {
	Description("Ops ticket details")
	Attribute("id", String, "ticket ID")
	Attribute("url", String, func() {
		Description("ticket visit url")
		Format(FormatURI)
	})
	Attribute("release_id", String, "release window ID")
	Attribute("change_id", String, "component publish flow ID")
	Attribute("component", String, "component name")
	Attribute("component_version", String, "component version derived from image tag")
	Required("id", "url", "component", "component_version")
})

var _ = Service("account", func() {
	Description("The current TiBuild user.")
	Error("Unauthorized", AccountUnauthorizedError, "Unauthorized")
	Method("me", func() {
		Description("Read the profile of the authenticated user.")
		Result(func() {
			Attribute("name", String, "Display name", func() { Example("Alex Lin") })
			Attribute("email", String, "Verified email address", func() { Example("alex@example.com") })
			Attribute("cacheControl", String, func() { Example("private, no-store") })
			Required("email", "cacheControl")
		})
		HTTP(func() {
			GET("/me")
			Response(StatusOK, func() {
				Header("cacheControl:Cache-Control")
			})
			Response("Unauthorized", StatusUnauthorized)
		})
	})
})

var AccountUnauthorizedError = Type("AccountUnauthorizedError", func() {
	Attribute("code", Int, func() { Example(401) })
	Attribute("message", String, func() { Example("authenticated user required") })
	Required("code", "message")
})
