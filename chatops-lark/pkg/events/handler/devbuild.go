package handler

import (
	"context"
	"errors"
	"fmt"

	"github.com/PingCAP-QE/ee-apps/chatops-lark/pkg/config"
)

// Configuration key for DevBuild URL in the config map
const cfgKeyDevBuildURL = "devbuild.api_url"

const devBuildHelpText = `Usage: /devbuild <subcommand> [args...]

Subcommands:
  trigger [options]  - Trigger a new dev build

Examples:
  /devbuild trigger --product tidb --version v6.5.0 --gitRef branch/master -e enterprise
  /devbuild trigger --product tikv --version v6.5.0 --gitRef branch/master --features failpoint
  /devbuild trigger --product tiflash --version v6.5.0 --gitRef branch/master

Serverless products: tidb-cse, pd-cse, tidb-operator-cse, cassandra-on-mysql, qdrant-on-tidb.
Serverless uses Tekton and linux (both architectures), linux/amd64 or linux/arm64.
Example: /devbuild trigger --product tidb-cse --version v8.5.3 --gitRef branch/main-8.5-keyspace --platform linux
The --version option is retained for compatibility; actual versions and tags are derived from Git.

Required options for trigger:
  --product string          Product to build (tidb, tikv, pd, etc.)
  --version string          Version to build (v1.2.3)
  --gitRef string           Git reference to build from (branch/<branch-name>, tag/<tag-name>, commit/<commit-sha> or pull/<number>)

Optional options for trigger:
  -e, --edition string      Product edition (community or enterprise, default: community)
  -p, --platform string     Build for platform (linux, darwin, linux/amd64, linux/arm64, darwin/amd64 or darwin/arm64, default: linux), only support when the engine is tekton.
  --pluginGitRef string     Git reference for plugins (only for enterprise tidb)
  --githubRepo string       GitHub repository (for forked repos)
  --features string         Build features (e.g., failpoint)
  --dryrun                  Dry run without actual build (default: false)
  --buildEnv string         Build environment variables (can be specified multiple times)
  --productDockerfile string Dockerfile URL for product
  --productBaseImg string   Product base image
  --builderImg string       Docker image for builder
  --targetImg string        Target image
  --engine string           Pipeline engine (tekton, default: tekton)

Use '/devbuild --help' or '/devbuild -h' to see this message.
`

func runCommandDevbuild(ctx context.Context, args []string) (string, error) {
	if len(args) == 0 {
		return "", errors.New(devBuildHelpText)
	}

	subCmd := args[0]
	switch subCmd {
	case "trigger":
		return runCommandDevbuildTrigger(ctx, args[1:])
	case "-h", "--help":
		return devBuildHelpText, NewInformationError("Requested command usage")
	default:
		return "", fmt.Errorf("unknown subcommand: %s", subCmd)
	}
}

func setupCtxDevbuild(ctx context.Context, config config.Config, sender *CommandActor) context.Context {
	newCtx := context.WithValue(ctx, ctxKeyLarkSenderEmail, sender.Email)
	newCtx = context.WithValue(newCtx, cfgKeyDevBuildURL, config.DevBuild.ApiURL)
	newCtx = withServiceAccountToken(newCtx, config.ServiceAccountTokenFile)

	return newCtx
}
