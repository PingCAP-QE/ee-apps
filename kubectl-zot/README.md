# kubectl-zot

Install the ee-ops Tencent Cloud Zot project ACL projection first. From this
directory run `go install .` and put the Go bin directory on PATH. Use
`kubectl plugin list` to check discovery. The plugin uses the current context
and namespace **zot** by default. Override them with --context, --kubeconfig
and -n. Only trusted registry administrators should hold the
zot-project-manager Role. A direct ConfigMap update can change every project.

```sh
kubectl zot validate
kubectl zot project list
kubectl zot project create demo --dry-run --diff
kubectl zot project create demo
kubectl zot member add demo --user alice@example.org --role writer
kubectl zot member set-role demo --user alice@example.org --role reader
kubectl zot member list demo
kubectl zot project get demo
kubectl zot project set-visibility demo public --dry-run
kubectl zot member remove demo --user alice@example.org
kubectl zot export > projects.yaml
```

Reader grants read, writer adds create and update, maintainer also adds delete.
Public adds read for anonymous and authenticated users. Private grants only
explicit members plus Zot administrators. Creating a project replaces the
catch-all access for its prefix, including CI group permissions. Check existing
repositories and automation first. The plugin does not inspect registry data.
Names use lowercase letters, digits and internal hyphens (max 63). Reserve
personal, mirrors and ttl-* for static ACLs. Keep this list synchronized with
ee-ops. Each project controls NAME/**, not an unprefixed image named NAME.

`project delete NAME` retires the prefix, clearing all members and public
access while retaining an explicit empty policy. Images remain. Reuse requires
administrative review of the underlying data. An empty anonymousPolicy array
marks an active private project. Omission with empty policies denotes retirement.
The plugin reads and writes the entire projects.yaml key with optimistic
concurrency. It replays changes on conflict. Keep an external backup before
bulk work. Validation checks the project document only. Verify publication and
real pull/push results separately as described in ee-ops.
