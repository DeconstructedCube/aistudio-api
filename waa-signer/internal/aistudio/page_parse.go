package aistudio

import (
	"encoding/json"
	"fmt"
	"html"
	"net/url"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
	"github.com/Mag1cFall/AIStudio2API/internal/waa"
)

type pageFlags struct {
	loggingContextMaxAge  int64
	buildAgency           *bool
	interactionModels     []string
	interactionBackground bool
	defaultModel          string
}

var (
	loggingContextMaxAgePattern = regexp.MustCompile(`"NHyHAe":(\d+)`)
	pageTogglesPattern          = regexp.MustCompile(`window\["_F_toggles_default_MakerSuite"\] = \[([^\]]*)\]`)
	pageStringGlobalPattern     = regexp.MustCompile(`var (_F_cssRowKey|_F_combinedSignature) = '([^']*)'`)
	htmlTitlePattern            = regexp.MustCompile(`(?is)<title[^>]*>(.*?)</title>`)
	baseHrefPattern             = regexp.MustCompile(`(?is)<base\b[^>]*\bhref\s*=\s*["']([^"']*)["']`)
)

func parsePageFlags(body []byte) pageFlags {
	flags := pageFlags{
		buildAgency:  camoufoxnative.BuildAgencyFromHTML(body),
		defaultModel: camoufoxnative.DefaultPromptModelFromHTML(body),
	}
	flags.interactionModels, flags.interactionBackground = camoufoxnative.InteractionModelsFromHTML(body)
	if match := loggingContextMaxAgePattern.FindSubmatch(body); match != nil {
		flags.loggingContextMaxAge, _ = strconv.ParseInt(string(match[1]), 10, 64)
	}
	return flags
}

func loggingContextRequest(storage map[string]string, maxAge int64, now time.Time) []byte {
	var record struct {
		Timestamp json.Number `json:"timestamp"`
		Result    string      `json:"result"`
	}
	if maxAge <= 0 || json.Unmarshal([]byte(storage[loggingContextKey]), &record) != nil || record.Timestamp == "" || record.Result == "" {
		return []byte("[]")
	}
	stamp, err := record.Timestamp.Int64()
	if err != nil || now.UnixMilli()-stamp > maxAge {
		return []byte("[]")
	}
	if record.Result == "true" {
		return []byte("[1]")
	}
	return []byte("[0]")
}

func loggingContextRecord(body []byte, now time.Time) string {
	var response []json.RawMessage
	result := false
	if json.Unmarshal(body, &response) == nil && len(response) > 1 {
		var value string
		result = json.Unmarshal(response[1], &value) == nil && value == "B"
	}
	return fmt.Sprintf(`{"timestamp":%d,"result":"%t"}`, now.UnixMilli(), result)
}

func extractHTMLTitle(body []byte) string {
	match := htmlTitlePattern.FindSubmatch(body)
	if len(match) != 2 {
		return ""
	}
	title := strings.Join(strings.Fields(string(match[1])), " ")
	if len(title) > 120 {
		return title[:120]
	}
	return title
}

func extractBaseURI(body []byte, pageURL string) string {
	match := baseHrefPattern.FindSubmatch(body)
	if len(match) != 2 {
		return ""
	}
	rawHref := strings.TrimSpace(html.UnescapeString(string(match[1])))
	if rawHref == "" {
		return ""
	}
	base, err := url.Parse(pageURL)
	if err != nil {
		return ""
	}
	ref, err := url.Parse(rawHref)
	if err != nil {
		return ""
	}
	return base.ResolveReference(ref).String()
}

func pageGlobals(body []byte) map[string]any {
	globals := map[string]any{}
	if match := pageTogglesPattern.FindSubmatch(body); match != nil {
		toggles := []any{}
		for _, item := range strings.Split(string(match[1]), ",") {
			if value, err := strconv.ParseInt(strings.TrimSpace(item), 0, 64); err == nil {
				toggles = append(toggles, float64(value))
			}
		}
		globals["_F_toggles_default_MakerSuite"] = toggles
	}
	for _, match := range pageStringGlobalPattern.FindAllSubmatch(body, -1) {
		globals[string(match[1])] = string(match[2])
	}
	return globals
}

func requiresTrustedScripts(policies []string) bool {
	for _, policy := range policies {
		for _, directive := range strings.FieldsFunc(policy, func(character rune) bool { return character == ';' || character == ',' }) {
			fields := strings.Fields(directive)
			if len(fields) > 1 && strings.EqualFold(fields[0], "require-trusted-types-for") && slices.Contains(fields[1:], "'script'") {
				return true
			}
		}
	}
	return false
}

func profileFromFingerprint(config map[string]any) (waa.Profile, string, string) {
	profile := waa.Profile{Window: map[string]any{}, Navigator: map[string]any{}, Screen: map[string]any{}, Document: map[string]any{}}
	for key, value := range config {
		scope, name, found := strings.Cut(key, ".")
		if !found {
			continue
		}
		switch scope {
		case "navigator":
			profile.Navigator[name] = value
		case "screen":
			profile.Screen[name] = value
		case "window":
			profile.Window[name] = value
		}
	}
	for _, name := range []string{"availLeft", "availTop"} {
		if _, ok := profile.Screen[name]; !ok {
			profile.Screen[name] = 0
		}
	}
	for _, device := range []struct{ count, kind string }{{"mediaDevices:micros", "audioinput"}, {"mediaDevices:webcams", "videoinput"}} {
		if count, _ := numberValue(config[device.count]); count > 0 {
			profile.MediaInputs = append(profile.MediaInputs, device.kind)
		}
	}
	profile.Navigator["doNotTrack"] = "unspecified"
	profile.Navigator["globalPrivacyControl"] = false
	if _, ok := profile.Navigator["languages"]; !ok {
		if language, _ := config["navigator.language"].(string); language != "" {
			profile.Navigator["languages"] = camoufoxnative.LocaleLanguages(language)
		}
	}
	if width, ok := numberValue(profile.Window["outerWidth"]); ok {
		if _, has := profile.Window["innerWidth"]; !has {
			profile.Window["innerWidth"] = width
		}
	}
	if height, ok := numberValue(profile.Window["outerHeight"]); ok {
		if _, has := profile.Window["innerHeight"]; !has {
			profile.Window["innerHeight"] = max(1, height-firefoxInnerHeightDiff)
		}
	}
	if sx, ok := numberValue(profile.Window["screenX"]); ok {
		profile.Window["mozInnerScreenX"] = sx
		if sy, hasSY := numberValue(profile.Window["screenY"]); hasSY {
			outerH, _ := numberValue(profile.Window["outerHeight"])
			innerH, _ := numberValue(profile.Window["innerHeight"])
			profile.Window["mozInnerScreenY"] = sy + max(0, outerH-innerH)
		}
	}
	userAgent, _ := config["navigator.userAgent"].(string)
	if userAgent == "" {
		userAgent = publicDiscoveryUserAgent
	}
	acceptLanguage := defaultAcceptLanguage
	if language, _ := config["navigator.language"].(string); language != "" {
		acceptLanguage = camoufoxnative.AcceptLanguageHeader(language)
	}
	return profile, userAgent, acceptLanguage
}

func numberValue(value any) (float64, bool) {
	switch number := value.(type) {
	case float64:
		return number, true
	case int:
		return float64(number), true
	case json.Number:
		parsed, err := number.Float64()
		return parsed, err == nil
	}
	return 0, false
}

func documentCookieAt(state StorageState, pageURL string, now time.Time) (string, error) {
	target, err := url.Parse(pageURL)
	if err != nil {
		return "", err
	}
	nowSeconds := float64(now.UnixNano()) / 1e9
	type candidate struct {
		cookie StateCookie
		index  int
	}
	candidates := make([]candidate, 0, len(state.Cookies))
	for index, cookie := range state.Cookies {
		if cookie.HTTPOnly || cookie.PartitionKey != "" {
			continue
		}
		if cookie.Expires >= 0 && cookie.Expires <= nowSeconds {
			continue
		}
		if !cookieDomainMatches(cookie.Domain, target.Hostname()) || !cookiePathMatches(cookie.Path, target.EscapedPath()) {
			continue
		}
		candidates = append(candidates, candidate{cookie: cookie, index: index})
	}
	sort.SliceStable(candidates, func(left, right int) bool {
		if len(candidates[left].cookie.Path) == len(candidates[right].cookie.Path) {
			return candidates[left].index < candidates[right].index
		}
		return len(candidates[left].cookie.Path) > len(candidates[right].cookie.Path)
	})
	parts := make([]string, 0, len(candidates))
	for _, item := range candidates {
		parts = append(parts, item.cookie.Name+"="+item.cookie.Value)
	}
	return strings.Join(parts, "; "), nil
}
