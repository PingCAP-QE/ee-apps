package main

import (
	"context"
	"fmt"
	"github.com/pmezard/go-difflib/difflib"
	"github.com/spf13/cobra"
	"gopkg.in/yaml.v3"
	"io"
	core "k8s.io/api/core/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	client "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/tools/clientcmd"
	"k8s.io/client-go/util/retry"
	"maps"
	"os"
	"slices"
	"strings"
)

const cmName = "zot-projects"
const key = "projects.yaml"

type options struct {
	op, name, user, group, role, visibility, ns, ctx, config string
	public, dry, diff                                        bool
}
type store interface {
	Get(context.Context, string, meta.GetOptions) (*core.ConfigMap, error)
	Update(context.Context, *core.ConfigMap, meta.UpdateOptions) (*core.ConfigMap, error)
}

func (o options) run(ctx context.Context, s store, w io.Writer) error {
	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		cm, err := s.Get(ctx, cmName, meta.GetOptions{})
		if err != nil {
			return err
		}
		raw := cm.Data[key]
		d, err := decode(raw)
		if err != nil {
			return err
		}
		repos := d.HTTP.Access.Repos
		switch o.op {
		case "export":
			_, err = io.WriteString(w, raw)
			return err
		case "validate":
			fmt.Fprintln(w, "Project ACL valid")
			return nil
		case "projects":
			for _, k := range slices.Sorted(maps.Keys(repos)) {
				r := repos[k]
				if !r.retired() {
					fmt.Fprintf(w, "%s\t%s\t%d\n", strings.TrimPrefix(strings.TrimSuffix(k, "/**"), projectPrefix), r.visibility(), len(r.Policies))
				}
			}
			return nil
		case "get", "members":
			r := repos[projectKey(o.name)]
			if r == nil {
				return fmt.Errorf("unknown project")
			}
			if r.retired() {
				fmt.Fprintln(w, "retired")
				return nil
			}
			if o.op == "get" {
				fmt.Fprintln(w, o.name, r.visibility())
			}
			for _, p := range r.Policies {
				fmt.Fprintf(w, "%s\t%s", p.member(), p.role())
				if len(p.Conditions) > 0 {
					fmt.Fprint(w, "\tconditional")
				}
				fmt.Fprintln(w)
			}
			return nil
		}
		before, err := yaml.Marshal(d)
		if err != nil {
			return err
		}
		if err = o.change(d); err != nil {
			return err
		}
		b, err := yaml.Marshal(d)
		if err != nil {
			return err
		}
		if string(before) == string(b) {
			fmt.Fprintln(w, "Unchanged")
			return nil
		}
		if _, err = decode(string(b)); err != nil {
			return err
		}
		if o.diff || o.dry {
			diff, err := difflib.GetUnifiedDiffString(difflib.UnifiedDiff{A: difflib.SplitLines(raw), B: difflib.SplitLines(string(b)), FromFile: key, ToFile: key, Context: 3})
			if err != nil {
				return err
			}
			fmt.Fprint(w, diff)
		}
		if o.dry {
			return nil
		}
		cm.Data[key] = string(b)
		saved, err := s.Update(ctx, cm, meta.UpdateOptions{})
		if err != nil {
			return err
		}
		fmt.Fprintf(w, "ConfigMap updated (resourceVersion %s). Zot reload unconfirmed.\n", saved.ResourceVersion)
		return nil
	})
}
func root() *cobra.Command {
	var o options
	c := &cobra.Command{Use: "kubectl-zot", Short: "Manage Zot project permissions", SilenceUsage: true}
	f := c.PersistentFlags()
	f.StringVarP(&o.ns, "namespace", "n", "zot", "target namespace")
	f.StringVar(&o.ctx, "context", "", "kubeconfig context")
	f.StringVar(&o.config, "kubeconfig", "", "kubeconfig path")
	f.BoolVar(&o.dry, "dry-run", false, "display changes without writing")
	f.BoolVar(&o.diff, "diff", false, "display unified diff")
	projects := &cobra.Command{Use: "project", Short: "Manage project namespaces"}
	members := &cobra.Command{Use: "member", Short: "Manage project users and groups"}
	c.AddCommand(projects, members)
	add := func(parent *cobra.Command, use, op string) *cobra.Command {
		cmd := &cobra.Command{Use: use, Args: cobra.ExactArgs(len(strings.Fields(use)) - 1), RunE: func(cmd *cobra.Command, args []string) error {
			o.op = op
			if len(args) > 0 {
				o.name = args[0]
			}
			if len(args) > 1 {
				o.visibility = args[1]
			}
			rules := clientcmd.NewDefaultClientConfigLoadingRules()
			rules.ExplicitPath = o.config
			cfg, err := clientcmd.NewNonInteractiveDeferredLoadingClientConfig(rules, &clientcmd.ConfigOverrides{CurrentContext: o.ctx}).ClientConfig()
			if err != nil {
				return err
			}
			api, err := client.NewForConfig(cfg)
			if err != nil {
				return err
			}
			return o.run(cmd.Context(), api.ConfigMaps(o.ns), cmd.OutOrStdout())
		}}
		parent.AddCommand(cmd)
		return cmd
	}
	add(projects, "list", "projects")
	add(projects, "get NAME", "get")
	add(projects, "create NAME", "create").Flags().BoolVar(&o.public, "public", false, "allow anonymous reads")
	add(projects, "delete NAME", "delete").Short = "Retire a namespace and deny access without removing images"
	add(projects, "set-visibility NAME public|private", "set-visibility")
	add(members, "list NAME", "members")
	for _, op := range []string{"add", "remove", "set-role"} {
		cmd := add(members, op+" NAME", op)
		cmd.Flags().StringVar(&o.user, "user", "", "exact Zot username")
		cmd.Flags().StringVar(&o.group, "group", "", "exact Zot group name")
		cmd.MarkFlagsMutuallyExclusive("user", "group")
		cmd.MarkFlagsOneRequired("user", "group")
		if op != "remove" {
			cmd.Flags().StringVar(&o.role, "role", "", "reader, writer or maintainer")
		}
	}
	add(c, "validate", "validate").Short = "Check the project ACL schema"
	add(c, "export", "export").Short = "Print the current ACL as YAML"
	return c
}
func main() {
	if root().Execute() != nil {
		os.Exit(1)
	}
}
