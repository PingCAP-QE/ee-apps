package impl

import (
	"net/url"
	"strings"
	"unicode"

	"github.com/PingCAP-QE/ee-apps/tibuild/internal/service/gen/devbuild"
	"github.com/PingCAP-QE/ee-apps/tibuild/pkg/config"
)

type devbuildArtifactLinks struct {
	imageSyncURL        string
	deliveryApprovalURL string
}

func (s *devbuildsrvc) configureArtifactLinks(cfg *config.Service) {
	s.artifactLinks.Store(&devbuildArtifactLinks{
		imageSyncURL:        strings.TrimSpace(cfg.Lark.ImageSyncURL),
		deliveryApprovalURL: strings.TrimSpace(cfg.DevBuild.DeliveryApprovalURL),
	})
}

func (s *devbuildsrvc) addArtifactLinks(report *devbuild.BuildReport) {
	links := s.artifactLinks.Load()
	if links == nil {
		return
	}
	for _, image := range report.Images {
		image.SyncURL = nonEmptyPtr(imageSyncURL(links.imageSyncURL, image.URL))
	}
	for _, binary := range report.Binaries {
		binary.ApprovalURL = nonEmptyPtr(deliveryApprovalURL(links.deliveryApprovalURL, binary.OciFile))
	}
}

func deliveryApprovalURL(base string, file *devbuild.OciFile) string {
	if file == nil || !validHTTPURL(base) {
		return ""
	}
	// Delivery Approval interprets these fields as one whitespace-delimited
	// target. A comma in a filename would prefill multiple targets.
	for _, value := range []string{file.Repo, file.Tag, file.File} {
		if value == "" || strings.IndexFunc(value, unicode.IsSpace) >= 0 {
			return ""
		}
	}
	if strings.Contains(file.File, ",") {
		return ""
	}
	u, _ := url.Parse(base)
	query := u.Query()
	query.Set("repository", file.Repo)
	query.Set("tag", file.Tag)
	query.Set("file", file.File)
	query.Del("files")
	u.RawQuery = query.Encode()
	return u.String()
}
