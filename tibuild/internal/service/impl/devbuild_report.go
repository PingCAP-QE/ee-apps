package impl

import (
	"cmp"
	"regexp"
	"slices"
	"strings"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/database/schema"
)

func sortReportArtifacts(binaries []schema.OciArtifact, images []schema.ImageArtifact) {
	slices.SortStableFunc(binaries, func(a, b schema.OciArtifact) int {
		return compareArtifacts(a.Platform, a.Tag, a.Repo, b.Platform, b.Tag, b.Repo)
	})
	slices.SortStableFunc(images, func(a, b schema.ImageArtifact) int {
		repoA, tagA := splitImageReference(a.URL)
		repoB, tagB := splitImageReference(b.URL)
		return compareArtifacts(a.Platform, tagA, repoA, b.Platform, tagB, repoB)
	})
}

func compareArtifacts(platformA, tagA, repoA, platformB, tagB, repoB string) int {
	if platformA != platformB {
		switch {
		case platformA == MultiArch:
			return -1
		case platformB == MultiArch:
			return 1
		default:
			return cmp.Compare(platformA, platformB)
		}
	}
	if tagA == tagB {
		return cmp.Compare(repoA, repoB)
	}
	familyA, shaA, partsA := tagPriority(tagA, platformA)
	familyB, shaB, partsB := tagPriority(tagB, platformB)
	return cmp.Or(cmp.Compare(familyA, familyB), cmp.Compare(shaB, shaA),
		cmp.Compare(partsB, partsA), cmp.Compare(tagA, tagB))
}

var (
	versionTag = regexp.MustCompile(`^v[0-9]`)
	// Git ref tags use -<sha>, git describe uses -g<sha>. A build
	// profile such as -nextgen may follow either suffix.
	commitSuffix = regexp.MustCompile(`(?:^|-)g?([[:xdigit:]]{7,40})(?:-[a-z-]+)?$`)
)

func tagPriority(tag, platform string) (family, shaLength, parts int) {
	if platform != "" && platform != MultiArch {
		tag = strings.TrimSuffix(tag, "_"+strings.ReplaceAll(platform, "/", "_"))
	}
	switch {
	case versionTag.MatchString(tag):
		family = 0
	case tag == "" || tag == "latest" || strings.HasPrefix(tag, "@"):
		family = 2
	default:
		family = 1 // Git ref
	}
	if match := commitSuffix.FindStringSubmatch(tag); match != nil {
		shaLength = len(match[1])
	}
	// Prefer a full version over shorter aliases such as v8.5 or v8.
	parts = strings.Count(tag, ".") + strings.Count(tag, "-")
	return
}
