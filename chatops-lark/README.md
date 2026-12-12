# ChatOps Lark Bot

## Debug or Run locally

You can run it by following steps:

1. Prepare the configuration file `config.yaml`. An example configuration file is provided at `config.yaml.example`:
  ```yaml
  # Bot configuration. Both values are required and are loaded from this file
  # only; the server has no app-id/app-secret command-line options.
  app_id: <app_id>
  app_secret: <app_secret>

  # Cherry pick configuration
  cherry_pick_invite:
    audit_webhook: "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"
    github_token: "ghp_xxx"
    # off | observe | enforce. Roll out observe first, then enforce with the
    # people who actually use the command in allowed_users.
    mode: "off"
    allowed_users: []

  # Ask command configuration
  ask:
    llm:
      azure_config:
        api_key: "your-api-key"
        base_url: "https://your-deployment.openai.azure.com"
        api_version: "2023-05-15"
      model: "gpt-4"
      system_prompt: "You are a helpful assistant for PingCAP employees."
      mcp_servers:
        tidb_server:
          base_url: "https://mcp-server.example.com"

  # DevBuild configuration
  devbuild:
    api_url: "https://tibuild.pingcap.net/api/v2/devbuilds"

  # RepoAdmins command configuration
  repo_admins:
    audit_webhook: "https://open.feishu.cn/open-apis/bot/v2/hook/xxx"
    github_token: "ghp_xxx"
  ```

2. Run the lark bot app:
  ```bash
  go run ./cmd/server [-config=config.yaml] [-debug] [-http-addr=:8080]
  ```

## DevBuild commands

`/devbuild trigger` uses Tekton by default. You can omit `--engine` or set
`--engine tekton`. Jenkins has been retired: `--engine jenkins` returns a local
error before any request is sent to TiBuild, including with `--dryrun`.
Other engine values are also rejected locally; use the lowercase `tekton` value.

Use `/devbuild trigger --product tidb --gitRef branch/master` to start a build.
`--version` is optional and deprecated. Existing commands can still send it as
request metadata. Build versions and tags come from Git.

## Deployment

We are deploying the bot with GitOps using FluxCD, the manifest is in the [`chatops-lark` directory in `ee-ops`](https://github.com/PingCAP-QE/ee-ops/tree/main/apps/gcp/chatops-lark).
So if you want to bump the image or update the configuration, you contribute a PR to the repository.

The in-cluster `config.yaml` is rendered by External Secrets Operator from the
`gcp_chatops_lark_json` Secret Manager entry; `app_id`/`app_secret` are merged
into that file. The container receives only `-config /etc/chatops-lark/config.yaml`
and no longer gets `APP_ID`/`APP_SECRET` environment variables or
`-app-id`/`-app-secret` arguments.
