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
All managed projects live below the fixed `projects/` root. CLI names are relative:
`project create demo` controls `projects/demo/**`, and `project create a/b`
controls `projects/a/b/**`. Each path segment uses lowercase letters, digits
and internal hyphens (max 63). Empty segments, wildcards and dot segments are
rejected. A project name is a namespace; push an image below it, for example
`cr.pingcap.net/projects/demo/app:v1`.

Nested projects have independent ACLs. Before a child has its own rule, paths
below it follow the parent rule. Once created, the child's more specific rule
replaces the parent policy for that subtree; parent members are not automatically
child members. A parent need not exist before creating a child. Deleting a
parent does not delete or revoke independently configured children. Zot global
administrators retain access. The static `projects/**` fallback denies
unallocated top-level project namespaces; static ACLs may not add rules beneath it.
See [Zot path matching](https://zotregistry.dev/v2.1.22/articles/authn-authz/).

Deploy the companion ee-ops namespace validation before using this CLI version.
Existing top-level active projects must be migrated after reviewing repository
paths and consumers; this CLI does not move image data. Top-level deny-only
rules are accepted as legacy tombstones and are preserved by all writes. Active
or public top-level rules are rejected. The new CLI intentionally refuses an
unmigrated active configuration rather than silently changing its meaning.

`project delete NAME` retires the prefix, clearing all members and public
access while retaining an explicit empty policy. Images remain. Reuse requires
administrative review of the underlying data. An empty anonymousPolicy array
marks an active private project. Omission with empty policies denotes retirement.
The plugin reads and writes the entire projects.yaml key with optimistic
concurrency. It replays changes on conflict. Keep an external backup before
bulk work. Validation checks the project document only. Verify publication and
real pull/push results separately as described in ee-ops.
