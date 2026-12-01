"""Regression checks for dashboard image inputs and dependency layering.

Run with Python 3.11+: python3 -m unittest discover -s .github/tests -v.
The filter patterns deliberately use only exact paths and trailing /** prefixes.
"""

import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
FILTERS = json.loads((ROOT / ".github/dashboard-image-paths.json").read_text())
CI_IMAGES = {"ci-dashboard", "ci-dashboard-jobs"}
ALL_IMAGES = CI_IMAGES | {"cost-insight-jobs"}
DOCKERFILES = (
    "ci-dashboard/Dockerfile.app",
    "ci-dashboard/Dockerfile.jobs",
    "cost-insight/Dockerfile.jobs",
)


def selected_images(*paths):
    def matches(path, pattern):
        if pattern.endswith("/**"):
            return path.startswith(pattern[:-2])
        return path == pattern

    return {
        image
        for image, patterns in FILTERS.items()
        if any(matches(path, pattern) for path in paths for pattern in patterns)
    }


class DashboardBuildTests(unittest.TestCase):
    def test_filter_language_and_images(self):
        self.assertEqual(set(FILTERS), ALL_IMAGES)
        for patterns in FILTERS.values():
            for pattern in patterns:
                literal = pattern.removesuffix("/**")
                self.assertFalse(any(char in literal for char in "*?[]{}!"), pattern)

    def test_ci_images_always_publish_together(self):
        self.assertEqual(FILTERS["ci-dashboard"], FILTERS["ci-dashboard-jobs"])
        for path in (
            "ci-dashboard/src/ci_dashboard/api/main.py",
            "ci-dashboard/src/ci_dashboard/jobs/rules.json",
            "ci-dashboard/web/src/App.jsx",
            "ci-dashboard/sql/001_create_ci_l1_builds.sql",
            "ci-dashboard/Dockerfile.app",
            "ci-dashboard/Dockerfile.jobs",
            "ci-dashboard/.dockerignore",
            "ci-dashboard/README.md",
            "ci-dashboard/skaffold.yaml",
        ):
            with self.subTest(path=path):
                self.assertEqual(selected_images(path), CI_IMAGES)

    def test_cost_runtime_inputs(self):
        for path in (
            "cost-insight/src/cost_insight/jobs/cli.py",
            "cost-insight/src/cost_insight/data/rules.json",
            "cost-insight/sql/001_schema.sql",
            "cost-insight/pyproject.toml",
            "cost-insight/Dockerfile.jobs",
            "cost-insight/.dockerignore",
            "cost-insight/README.md",
        ):
            with self.subTest(path=path):
                self.assertEqual(selected_images(path), {"cost-insight-jobs"})

    def test_tests_docs_and_other_projects_do_not_build_dashboard_images(self):
        for path in (
            "ci-dashboard/tests/test_sync_builds.py",
            "cost-insight/tests/test_sync.py",
            "ci-dashboard/docs/design.md",
            "cost-insight/docs/example.sql",
            "ci-dashboard/scripts/local_probe.py",
            "roster/src/roster/main.py",
            ".github/tests/test_dashboard_build.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(selected_images(path), set())
        self.assertEqual(selected_images(), set())

    def test_shared_build_config_and_combined_changes(self):
        for path in (
            ".github/workflows/ci.yaml",
            ".github/workflows/release.yaml",
            ".github/workflows/build-dashboards.yaml",
            ".github/dashboard-image-paths.json",
        ):
            with self.subTest(path=path):
                self.assertEqual(selected_images(path), ALL_IMAGES)
        self.assertEqual(
            selected_images("ci-dashboard/web/src/App.jsx", "cost-insight/pyproject.toml"),
            ALL_IMAGES,
        )

    def test_every_local_copy_input_is_selected(self):
        for name in DOCKERFILES:
            dockerfile = ROOT / name
            project = dockerfile.parent
            for line in dockerfile.read_text().splitlines():
                if not line.startswith("COPY ") or line.startswith("COPY --from="):
                    continue
                for source in shlex.split(line)[1:-1]:
                    sample = project / source
                    if sample.is_dir():
                        sample = sample / "nested/new-resource.json"
                    relative = sample.relative_to(ROOT).as_posix()
                    with self.subTest(dockerfile=name, source=source):
                        self.assertIn(
                            "cost-insight-jobs" if project.name == "cost-insight" else "ci-dashboard",
                            selected_images(relative),
                        )

    def test_workflow_bindings_and_tagger_versions(self):
        workflow = (ROOT / ".github/workflows/build-dashboards.yaml").read_text()
        for contract in (
            "filters: .github/dashboard-image-paths.json",
            "PROJECT: ${{ matrix.image == 'cost-insight-jobs' && 'cost-insight' || 'ci-dashboard' }}",
            "file: ${{ env.PROJECT }}/Dockerfile.${{ matrix.image == 'ci-dashboard' && 'app' || 'jobs' }}",
            "push: ${{ inputs.publish }}",
            "cache-from: type=gha,scope=${{ matrix.image }}-amd64",
            "cache-to: type=gha,mode=max,scope=${{ matrix.image }}-amd64",
        ):
            self.assertIn(contract, workflow)
        versions = []
        for name in ("ci.yaml", "release.yaml", "build-dashboards.yaml"):
            text = (ROOT / ".github/workflows" / name).read_text()
            versions.append(re.search(r"^\s*SKAFFOLD_VER:\s*(\S+)", text, re.MULTILINE).group(1))
        self.assertEqual(len(set(versions)), 1)

    def test_dependency_commands_use_canonical_metadata_before_source(self):
        for name in DOCKERFILES:
            path = ROOT / name
            text = path.read_text()
            command = next(line for line in text.splitlines() if line.startswith("RUN python -c "))
            code = shlex.split(command.removesuffix("\\"))[3]
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=path.parent,
                text=True, capture_output=True, check=True,
            )
            metadata = tomllib.loads((path.parent / "pyproject.toml").read_text())
            with self.subTest(dockerfile=name):
                self.assertEqual(result.stdout.splitlines(), metadata["project"]["dependencies"])
                self.assertLess(text.index(command), text.index("COPY src ./src"))
                self.assertGreater(
                    text.index("pip install --no-deps --no-build-isolation ."),
                    text.index("COPY src ./src"),
                )


if __name__ == "__main__":
    unittest.main()
