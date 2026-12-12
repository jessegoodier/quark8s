package main

// What's new in the workspace images, for the dashboard (dashboard.go). Two files beside the persona templates
// (WORKSPACE_TEMPLATE_DIR, from k8s/workspaces/):
//
//   changelog.yaml        one entry per image version (IMAGE_VERSION, images/base/Containerfile), newest first:
//                         scripts/image-changelog.py drafts it in the bump PR, people edit it.
//   image-versions.yaml  template name -> the image version it runs: scripts/image-push.py adds a line per pin.
//
// A workspace runs a template, not a version, so the second file is how the dashboard knows which entries an update
// brings: those after the running template's version, up to the pinned template's.

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"

	"sigs.k8s.io/yaml"
)

const (
	changelogFile     = "changelog.yaml"
	imageVersionsFile = "image-versions.yaml"
)

// changeEntry is one image version's notes.
type changeEntry struct {
	Version  string   `json:"version"`  // the image version, e.g. 0.4.4
	Date     string   `json:"date"`     // YYYY-MM-DD
	Title    string   `json:"title"`    // one line
	Changes  []string `json:"changes"`  // what a user notices, one line each
	Personas []string `json:"personas"` // only these personas get it; none: every persona
}

// forPersona reports whether persona's workspaces get this entry.
func (e changeEntry) forPersona(persona string) bool {
	return len(e.Personas) == 0 || slices.Contains(e.Personas, persona)
}

type changelog struct {
	entries []changeEntry     // newest first
	images  map[string]string // template name -> image version
}

// loadChangelog reads both files from dir. A missing file is an empty one: the dashboard then shows versions without
// notes. A malformed one is an error.
func loadChangelog(dir string) (*changelog, error) {
	c := &changelog{images: map[string]string{}}
	if err := readYAML(filepath.Join(dir, changelogFile), &c.entries); err != nil {
		return nil, err
	}
	for _, e := range c.entries {
		if _, ok := parseVersion(e.Version); !ok {
			return nil, fmt.Errorf("%s: version %q is not MAJOR.MINOR.PATCH", changelogFile, e.Version)
		}
	}
	slices.SortStableFunc(c.entries, func(a, b changeEntry) int { return compareVersions(b.Version, a.Version) })
	if err := readYAML(filepath.Join(dir, imageVersionsFile), &c.images); err != nil {
		return nil, err
	}
	for t, v := range c.images {
		if _, ok := parseVersion(v); !ok {
			return nil, fmt.Errorf("%s: %s: version %q is not MAJOR.MINOR.PATCH", imageVersionsFile, t, v)
		}
	}
	return c, nil
}

func readYAML(path string, v any) error {
	b, err := os.ReadFile(path) //nolint:gosec // path is a fixed manifest file inside the mounted configmap dir
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if err := yaml.UnmarshalStrict(b, v); err != nil {
		return fmt.Errorf("%s: %w", filepath.Base(path), err)
	}
	return nil
}

// imageOf is the image version template runs; "" when unknown.
func (c *changelog) imageOf(template string) string {
	template = sourceTemplate(template)
	if c != nil && c.images[template] != "" {
		return c.images[template]
	}
	return kindImageVersion(template)
}

// kindTemplateNumber is scripts/kind.py's template number (kind_template): the image version as
// MAJOR*10000+MINOR*100+PATCH, then a 5-digit checksum of the template. EKS templates count up from v1 instead, and
// stay far below 6 digits.
var kindTemplateNumber = regexp.MustCompile(`^workspace-[a-z0-9-]+-v(\d{6,})$`)

// kindImageVersion is the image version a kind template's name carries, e.g. workspace-base-v40445740 -> 0.4.4.
func kindImageVersion(template string) string {
	m := kindTemplateNumber.FindStringSubmatch(template)
	if m == nil {
		return ""
	}
	n, err := strconv.Atoi(m[1][:len(m[1])-5])
	if err != nil {
		return ""
	}
	return fmt.Sprintf("%d.%d.%d", n/10000, n/100%100, n%100)
}

// between is persona's entries after version from and up to version to, newest first: what an update from one to the
// other brings. from "" (unknown) has no lower bound; to "" has no upper bound.
func (c *changelog) between(from, to, persona string) []changeEntry {
	if c == nil {
		return nil
	}
	var out []changeEntry
	for _, e := range c.entries {
		if (from == "" || compareVersions(e.Version, from) > 0) && (to == "" || compareVersions(e.Version, to) <= 0) &&
			e.forPersona(persona) {
			out = append(out, e)
		}
	}
	return out
}

// recent is persona's newest n entries.
func (c *changelog) recent(persona string, n int) []changeEntry {
	all := c.between("", "", persona)
	return all[:min(n, len(all))]
}

var versionPattern = regexp.MustCompile(`^(\d+)\.(\d+)\.(\d+)$`)

func parseVersion(v string) ([3]int, bool) {
	var out [3]int
	m := versionPattern.FindStringSubmatch(v)
	if m == nil {
		return out, false
	}
	for i := range out {
		n, err := strconv.Atoi(m[i+1])
		if err != nil {
			return out, false
		}
		out[i] = n
	}
	return out, true
}

// compareVersions orders MAJOR.MINOR.PATCH versions numerically (0.3.10 after 0.3.9); an invalid one sorts first.
func compareVersions(a, b string) int {
	va, oka := parseVersion(a)
	vb, okb := parseVersion(b)
	switch {
	case oka && !okb:
		return 1
	case !oka && okb:
		return -1
	}
	return slices.Compare(va[:], vb[:])
}
