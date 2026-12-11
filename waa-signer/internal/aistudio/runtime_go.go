package aistudio

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/Mag1cFall/AIStudio2API/internal/camoufoxnative"
	"github.com/Mag1cFall/AIStudio2API/internal/waa"
	"github.com/Mag1cFall/AIStudio2API/internal/waa/rhythm"
)

const (
	waaCreateURL           = "https://waa-pa.clients6.google.com/$rpc/google.internal.waa.v1.Waa/Create"
	waaRequestKey          = "lmnUSbltwc5ULv48iKLX"
	waaAPIKey              = "AIzaSyBGb5fGAyC-pRcRU6MUHb__b_vKha71HRE"
	waaLifetime            = 12 * time.Hour
	makerSuiteRPCURL       = "https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/"
	loggingContextURL      = makerSuiteRPCURL + "GetLoggingContext"
	acceptTermsURL         = makerSuiteRPCURL + "AcceptTerms"
	firefoxInnerHeightDiff = 85
	incidentsPollInterval  = 10 * time.Minute
	vmRefreshRetryInterval = 5 * time.Minute
	vmRefreshTimeout       = 2 * time.Minute
	loggingContextKey      = "ais_glcr"
)

// workerRuntime 定义 SpiderMonkey WAA runtime 向 NativeWorker 暴露的能力
type workerRuntime interface {
	Proof(context.Context, string, string) (string, error)
	RunProof(context.Context, string, string) (string, error)
	SubmitProof(context.Context, string, string, int) (string, error)
	RerunProof(context.Context, string, int) (string, error)
	ProtocolHeaders(context.Context) (http.Header, error)
	PageCatalog() camoufoxnative.PageCatalog
	SendProtected(context.Context, string, http.Header, []byte) (*camoufoxnative.ProtectedResponse, error)
	StorageCookies(context.Context) ([]byte, error)
	StorageState(context.Context) (StorageState, error)
	MergeSetCookieHeaders(context.Context, []string, string) error
	Reload(context.Context) (workerRuntime, error)
	Close() error
}

var waaInterpreterHashes sync.Map

type goWAARuntime struct {
	options        camoufoxnative.Options
	client         *http.Client
	profile        waa.Profile
	userAgent      string
	acceptLanguage string
	pageURL        string
	pageLoaded     time.Time
	pageFlags      pageFlags
	headers        http.Header
	pageCatalog    camoufoxnative.PageCatalog
	cacheDirectory string

	storageMu sync.Mutex
	storage   StorageState

	vmMu            sync.Mutex
	vm              *waa.Runtime
	vmExpires       time.Time
	interpreterHash string
	interpreter     string
	closed          bool
	refreshTimer    *time.Timer
	incidentsTimer  *time.Timer
	pointer         *waa.Pointer
	rhythm          rhythm.Rhythm
	running         *waa.Runtime

	clientHandedOff atomic.Bool
}

type pageRPC struct {
	method string
	body   string
}

var pageCatalogStartupRPCs = []pageRPC{
	{"GetAiStudioBenefitTier", "[]"},
	{"ListModels", "[]"},
}

var pageStartupRPCs = []pageRPC{
	{"GetUserPreferences", "[]"},
	{"GenerateAccessToken", `["users/me"]`},
	{"ListIncidentsHistory", "[]"},
	{"ListPromos", "[]"},
}

var pageFollowupRPCs = []pageRPC{
	{"ListRecentApplets", "[]"},
	{"ListPrompts", "[100]"},
}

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

func newGoWAAHTTPClient(proxyURL string) (*http.Client, error) {
	client, err := NewProxyHTTPClient(proxyURL)
	if err != nil {
		return nil, err
	}
	client.CheckRedirect = func(_ *http.Request, _ []*http.Request) error {
		return http.ErrUseLastResponse
	}
	return client, nil
}

// NewSpiderMonkeyWorker 启动单个账户的 Firefox 159 SpiderMonkey WAA runtime
func NewSpiderMonkeyWorker(ctx context.Context, accountID string, options camoufoxnative.Options) (*NativeWorker, error) {
	if accountID == "" {
		return nil, fmt.Errorf("缺少账户 ID")
	}
	reportGoStartup(options, camoufoxnative.StartupPreparingBrowser)
	runtime, fingerprint, err := newGoPageRuntime(options)
	if err != nil {
		return nil, err
	}
	worker := &NativeWorker{
		accountID: accountID,
		runtime:   runtime,
		state: WorkerState{
			AccountID: accountID,
			Phase:     WorkerBusy,
			PID:       os.Getpid(),
			RuntimeID: "spidermonkey-waa",
		},
	}
	if err := runtime.open(ctx, fingerprint); err != nil {
		_ = runtime.Close()
		return nil, err
	}
	worker.stateMu.Lock()
	worker.state.PageURL = runtime.pageURL
	worker.stateMu.Unlock()
	worker.setPhase(WorkerReady)
	return worker, nil
}

func (runtime *goWAARuntime) open(ctx context.Context, fingerprint map[string]any) error {
	options := runtime.options
	requestedModel := strings.TrimPrefix(strings.TrimSpace(options.Model), "models/")
	if requestedModel != "" {
		runtime.pageURL += "?model=" + url.QueryEscape(requestedModel)
	}
	if options.TemporaryChat {
		if strings.Contains(runtime.pageURL, "?") {
			runtime.pageURL += "&temporary=true"
		} else {
			runtime.pageURL += "?temporary=true"
		}
	}
	runtime.profile.PageURL = runtime.pageURL
	runtime.profile.HasFocus = true
	runtime.profile.Locale, _ = fingerprint["navigator.language"].(string)
	runtime.profile.TimeZone, _ = fingerprint["timezone"].(string)

	accountProfile, err := camoufoxnative.AccountProfileConfig(options)
	if err == nil {
		runtime.profile.ColorScheme = accountProfile.ColorScheme
		runtime.profile.FrameRate = accountProfile.FrameRate
		runtime.profile.HistoryLength = accountProfile.HistoryLength
	}
	if accountRhythm, rErr := camoufoxnative.AccountRhythm(options); rErr == nil {
		runtime.rhythm = accountRhythm
	} else {
		runtime.rhythm = rhythm.New()
	}
	if runtime.pointer == nil {
		runtime.pointer = waa.NewPointer()
	}

	originStorage := map[string]string{}
	for _, origin := range runtime.cookies().Origins {
		if origin.Origin != aiStudioOrigin {
			continue
		}
		for _, item := range origin.LocalStorage {
			originStorage[item.Name] = item.Value
		}
	}
	runtime.profile.LocalStorage = originStorage
	runtime.cacheDirectory = filepath.Join(filepath.Dir(filepath.Dir(options.StorageStatePath)), ".waa-interpreters")

	reportGoStartup(options, camoufoxnative.StartupLoadingAIStudio)
	apiKey, err := runtime.loadPage(ctx)
	if err != nil {
		return err
	}
	visitID, err := newVisitID()
	if err != nil {
		return err
	}
	reportGoStartup(options, camoufoxnative.StartupLocatingWAA)

	type loggingContext struct {
		extension string
		body      []byte
		err       error
	}
	loggingDone := make(chan loggingContext, 1)
	go func() {
		extension, body, err := runtime.loggingContextHeader(ctx, apiKey, visitID)
		loggingDone <- loggingContext{extension, body, err}
	}()

	type catalogResult struct {
		tier   []byte
		models []byte
	}
	catalogDone := make(chan catalogResult, 1)
	go func() {
		tier := runtime.sendPageRPCs(ctx, apiKey, visitID, "", pageCatalogStartupRPCs[:1])[0]
		models := runtime.sendPageRPCs(ctx, apiKey, visitID, "", pageCatalogStartupRPCs[1:])[0]
		catalogDone <- catalogResult{tier: tier, models: models}
	}()

	pageDone := make(chan struct{})
	go func() {
		runtime.sendPageRPCs(ctx, apiKey, visitID, "", pageStartupRPCs)
		close(pageDone)
	}()

	challenge, err := runtime.createChallenge(ctx, nil)
	logging := <-loggingDone
	catalog := <-catalogDone
	<-pageDone
	if err != nil {
		return err
	}
	if logging.err != nil {
		return logging.err
	}

	extension := logging.extension
	runtime.pageCatalog = camoufoxnative.PageCatalog{
		Logging:               logging.body,
		Tier:                  catalog.tier,
		Models:                catalog.models,
		BuildAgency:           runtime.pageFlags.buildAgency,
		InteractionModels:     runtime.pageFlags.interactionModels,
		InteractionBackground: runtime.pageFlags.interactionBackground,
		DefaultModel:          runtime.pageFlags.defaultModel,
	}

	runtime.headers = http.Header{}
	runtime.headers.Set("user-agent", runtime.userAgent)
	runtime.headers.Set("x-goog-api-key", apiKey)
	runtime.headers.Set("x-goog-authuser", strconv.Itoa(options.AuthUser))
	runtime.headers.Set("x-user-agent", "grpc-web-javascript/0.1")
	runtime.headers.Set("x-aistudio-visit-id", visitID)
	if extension != "" {
		runtime.headers.Set("x-goog-ext-519733851-bin", extension)
	}

	reportGoStartup(options, camoufoxnative.StartupBootstrappingWAA)
	followupDone := make(chan struct{})
	go func() {
		runtime.sendPageRPCs(ctx, apiKey, visitID, extension, pageFollowupRPCs)
		close(followupDone)
	}()
	vm, err := runtime.startVM(ctx, challenge)
	<-followupDone
	if err != nil {
		return err
	}
	if err := vm.Settle(ctx); err != nil {
		vm.Close()
		return err
	}
	runtime.vm = vm
	runtime.scheduleRefresh()
	runtime.scheduleIncidents(time.Now().Add(incidentsPollInterval), apiKey, visitID, extension)
	return nil
}

func (runtime *goWAARuntime) Reload(ctx context.Context) (workerRuntime, error) {
	options := runtime.options
	options.StartupProgress = nil
	next, fingerprint, err := pageRuntimeWithClient(options, runtime.client, runtime.cookies())
	if err != nil {
		return nil, err
	}
	if err := next.open(ctx, fingerprint); err != nil {
		next.clientHandedOff.Store(true)
		return nil, err
	}
	runtime.clientHandedOff.Store(true)
	return next, nil
}

func (runtime *goWAARuntime) scheduleIncidents(at time.Time, apiKey string, visitID string, extension string) {
	runtime.incidentsTimer = time.AfterFunc(time.Until(at), func() {
		runtime.vmMu.Lock()
		if runtime.closed {
			runtime.vmMu.Unlock()
			return
		}
		runtime.scheduleIncidents(at.Add(incidentsPollInterval), apiKey, visitID, extension)
		runtime.vmMu.Unlock()
		bgCtx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		runtime.sendPageRPCs(bgCtx, apiKey, visitID, extension, []pageRPC{{"ListIncidentsHistory", "[]"}})
	})
}

func (runtime *goWAARuntime) scheduleRefresh() {
	runtime.vmExpires = time.Now().Add(waaLifetime)
	runtime.scheduleRefreshAfter(waaLifetime)
}

func (runtime *goWAARuntime) scheduleRefreshAfter(delay time.Duration) {
	if runtime.refreshTimer != nil {
		runtime.refreshTimer.Stop()
	}
	runtime.refreshTimer = time.AfterFunc(delay, func() {
		runtime.vmMu.Lock()
		defer runtime.vmMu.Unlock()
		if runtime.closed {
			return
		}
		ctx, cancel := context.WithTimeout(context.Background(), vmRefreshTimeout)
		defer cancel()
		if _, err := runtime.currentVM(ctx, true); err != nil {
			slog.Warn(
				"WAA SpiderMonkey VM 刷新失败，稍后重试",
				"error", err,
				"retry_after", vmRefreshRetryInterval.String(),
			)
			runtime.scheduleRefreshAfter(vmRefreshRetryInterval)
		}
	})
}

func reportGoStartup(options camoufoxnative.Options, stage camoufoxnative.StartupStage) {
	if options.StartupProgress != nil {
		options.StartupProgress(stage)
	}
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

func (runtime *goWAARuntime) cookies() StorageState {
	runtime.storageMu.Lock()
	defer runtime.storageMu.Unlock()
	state := runtime.storage
	state.Cookies = append([]StateCookie(nil), runtime.storage.Cookies...)
	return state
}

func (runtime *goWAARuntime) mergeResponseCookies(response *http.Response, requestURL string) {
	headers := response.Header.Values("Set-Cookie")
	if len(headers) == 0 {
		return
	}
	runtime.storageMu.Lock()
	defer runtime.storageMu.Unlock()
	if err := runtime.storage.MergeSetCookieHeaders(headers, requestURL, time.Now()); err != nil {
		slog.Warn("WAA SpiderMonkey Cookie 写回失败", "url", requestURL, "error", err)
	}
}

func (runtime *goWAARuntime) do(ctx context.Context, method string, target string, body []byte, headers http.Header) (*http.Response, error) {
	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
	}
	request, err := http.NewRequestWithContext(ctx, method, target, reader)
	if err != nil {
		return nil, err
	}
	request.Header = headers.Clone()
	if request.Header.Get("User-Agent") == "" {
		request.Header.Set("User-Agent", runtime.userAgent)
	}
	if request.Header.Get("Accept-Language") == "" {
		request.Header.Set("Accept-Language", runtime.acceptLanguage)
	}
	if request.Header.Get("Accept-Encoding") == "" {
		request.Header.Set("Accept-Encoding", firefoxAcceptEncoding)
	}
	if cookieHeader, err := runtime.cookies().CookieHeader(target, time.Now()); err == nil && cookieHeader != "" {
		request.Header.Set("Cookie", cookieHeader)
	}
	response, err := runtime.client.Do(request)
	if err != nil {
		return nil, err
	}
	runtime.mergeResponseCookies(response, target)
	return response, nil
}

func pageRuntimeWithClient(options camoufoxnative.Options, client *http.Client, storage StorageState) (*goWAARuntime, map[string]any, error) {
	fingerprint, err := camoufoxnative.AccountFingerprint(options)
	if err != nil {
		return nil, nil, err
	}
	runtime := &goWAARuntime{options: options, client: client, storage: storage}
	runtime.profile, runtime.userAgent, runtime.acceptLanguage = profileFromFingerprint(fingerprint)
	pagePath := "/prompts/new_chat"
	if options.AuthUser > 0 {
		pagePath = fmt.Sprintf("/u/%d/prompts/new_chat", options.AuthUser)
	}
	runtime.pageURL = aiStudioOrigin + pagePath
	return runtime, fingerprint, nil
}

func newGoPageRuntime(options camoufoxnative.Options) (*goWAARuntime, map[string]any, error) {
	storage, err := LoadStorageState(options.StorageStatePath)
	if err != nil {
		return nil, nil, err
	}
	client, err := newGoWAAHTTPClient(options.Proxy)
	if err != nil {
		return nil, nil, err
	}
	runtime, fingerprint, err := pageRuntimeWithClient(options, client, storage)
	if err != nil {
		client.CloseIdleConnections()
		return nil, nil, err
	}
	return runtime, fingerprint, nil
}

func CheckSession(ctx context.Context, options camoufoxnative.Options) error {
	runtime, _, err := newGoPageRuntime(options)
	if err != nil {
		return err
	}
	if runtime.client != nil {
		defer runtime.client.CloseIdleConnections()
	}
	_, err = runtime.loadPage(ctx)
	return err
}

func (runtime *goWAARuntime) loadPage(ctx context.Context) (string, error) {
	headers := http.Header{}
	headers.Set("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
	headers.Set("Upgrade-Insecure-Requests", "1")
	headers.Set("Sec-Fetch-Dest", "document")
	headers.Set("Sec-Fetch-Mode", "navigate")
	headers.Set("Sec-Fetch-Site", "none")
	headers.Set("Sec-Fetch-User", "?1")
	headers.Set("Priority", "u=0, i")
	target := runtime.pageURL
	navigationStart := time.Now()
	for range 5 {
		timing := &connectionTiming{}
		reqCtx := context.WithValue(ctx, connectionTimingKey{}, timing)
		response, err := runtime.do(reqCtx, http.MethodGet, target, nil, headers)
		if err != nil {
			return "", fmt.Errorf("载入 AI Studio 页面: %w", err)
		}
		body, readErr := io.ReadAll(response.Body)
		_ = response.Body.Close()
		if readErr != nil {
			return "", fmt.Errorf("读取 AI Studio 页面: %w", readErr)
		}
		if response.StatusCode >= 300 && response.StatusCode < 400 {
			location, err := response.Location()
			if err != nil {
				return "", fmt.Errorf("AI Studio 页面跳转无效: %w", err)
			}
			if location.Hostname() == "accounts.google.com" && location.Path != "/info/servicerestricted" {
				return "", fmt.Errorf("%w url=%s", camoufoxnative.ErrAuthenticationRequired, location.String())
			}
			if strings.Contains(location.Hostname(), "myaccount.google.com") && strings.Contains(location.Path, "/restrictions") {
				return "", fmt.Errorf("AI Studio 账号服务受限 (servicerestricted): url=%s", location.String())
			}
			if denial := camoufoxnative.PageDenial(location); denial != nil {
				return "", denial
			}
			target = location.String()
			continue
		}
		if response.StatusCode != http.StatusOK {
			if bytes.Contains(body, []byte("servicerestricted")) || bytes.Contains(body, []byte("/restrictions/")) {
				return "", fmt.Errorf("AI Studio 账号服务受限 (servicerestricted, HTTP %d): url=%s", response.StatusCode, target)
			}
			return "", fmt.Errorf("AI Studio 页面返回 HTTP %d (url=%s)", response.StatusCode, target)
		}
		match := makerSuiteAPIKeyPattern.FindSubmatch(body)
		if len(match) != 2 || len(match[1]) == 0 {
			if bytes.Contains(body, []byte("servicerestricted")) || bytes.Contains(body, []byte("/restrictions/")) {
				return "", fmt.Errorf("AI Studio 账号服务受限 (servicerestricted): url=%s", target)
			}
			if title := extractHTMLTitle(body); title != "" {
				return "", fmt.Errorf("AI Studio 页面缺少 WIu0Nc (url=%s, title=%q)", target, title)
			}
			return "", fmt.Errorf("AI Studio 页面缺少 WIu0Nc (url=%s)", target)
		}
		runtime.pageLoaded = time.Now()
		runtime.pageFlags = parsePageFlags(body)
		runtime.profile.Globals = pageGlobals(body)
		runtime.profile.NavigationStart = navigationStart
		runtime.profile.BaseURI = extractBaseURI(body, target)
		navEntry, domLoading := navigationTiming(pageLoad{
			url:        target,
			protocol:   nextHopProtocol(response.Proto),
			started:    navigationStart,
			connection: timing,
			end:        time.Since(navigationStart),
			decoded:    len(body),
		})
		documentTiming(navEntry, time.Since(navigationStart))
		runtime.profile.Navigation = navEntry
		runtime.profile.DOMLoading = domLoading
		runtime.profile.TrustedTypes = requiresTrustedScripts(response.Header.Values("Content-Security-Policy"))
		return string(match[1]), nil
	}
	return "", errors.New("AI Studio 页面跳转次数过多")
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

func (runtime *goWAARuntime) rpcHeaders(apiKey string) (http.Header, error) {
	authorization, err := NewSigner().Authorization(runtime.cookies())
	if err != nil {
		return nil, err
	}
	headers := http.Header{}
	headers.Set("Accept", "*/*")
	headers.Set("Referer", aiStudioOrigin+"/")
	headers.Set("Content-Type", "application/json+protobuf")
	headers.Set("X-Goog-Api-Key", apiKey)
	headers.Set("X-Goog-AuthUser", strconv.Itoa(runtime.options.AuthUser))
	headers.Set("X-User-Agent", "grpc-web-javascript/0.1")
	headers.Set("Authorization", authorization)
	headers.Set("Origin", aiStudioOrigin)
	headers.Set("Sec-Fetch-Dest", "empty")
	headers.Set("Sec-Fetch-Mode", "cors")
	headers.Set("Sec-Fetch-Site", "same-site")
	return headers, nil
}

func (runtime *goWAARuntime) loggingContextHeader(ctx context.Context, apiKey string, visitID string) (string, []byte, error) {
	headers, err := runtime.rpcHeaders(apiKey)
	if err != nil {
		return "", nil, err
	}
	headers.Set("X-AIStudio-Visit-Id", visitID)
	reqBody := loggingContextRequest(runtime.profile.LocalStorage, runtime.pageFlags.loggingContextMaxAge, time.Now())
	response, err := runtime.do(ctx, http.MethodPost, loggingContextURL, reqBody, headers)
	if err != nil {
		return "", nil, fmt.Errorf("读取官网日志上下文: %w", err)
	}
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	if err != nil {
		return "", nil, err
	}
	if response.StatusCode != http.StatusOK {
		rpcErr := DecodeRPCError("GetLoggingContext", response.StatusCode, body)
		if response.StatusCode == http.StatusForbidden && rpcErr.Code == 7 {
			if denial := camoufoxnative.DenialForMessage(rpcErr.Message); denial != nil {
				return "", nil, denial
			}
		}
		return "", nil, rpcErr
	}
	if runtime.profile.LocalStorage == nil {
		runtime.profile.LocalStorage = map[string]string{}
	}
	runtime.profile.LocalStorage[loggingContextKey] = loggingContextRecord(body, time.Now())
	if termsBody, termsErr := acceptTermsBody(body); termsErr == nil && termsBody != nil {
		runtime.drain(runtime.do(ctx, http.MethodPost, acceptTermsURL, termsBody, headers))
	}
	encoded, err := encodeJSPBFields(body)
	if err != nil {
		return "", nil, fmt.Errorf("编码官网日志上下文: %w", err)
	}
	return base64.StdEncoding.EncodeToString(encoded), body, nil
}

func (runtime *goWAARuntime) sendPageRPCs(ctx context.Context, apiKey string, visitID string, extension string, rpcs []pageRPC) [][]byte {
	results := make([][]byte, len(rpcs))
	var group sync.WaitGroup
	for index, rpc := range rpcs {
		group.Go(func() {
			headers, err := runtime.rpcHeaders(apiKey)
			if err != nil {
				return
			}
			headers.Set("X-AIStudio-Visit-Id", visitID)
			if extension != "" {
				headers.Set("X-Goog-Ext-519733851-Bin", extension)
			}
			resp, err := runtime.do(ctx, http.MethodPost, makerSuiteRPCURL+rpc.method, []byte(rpc.body), headers)
			results[index] = runtime.drain(resp, err)
		})
	}
	group.Wait()
	return results
}

func (runtime *goWAARuntime) drain(response *http.Response, err error) []byte {
	if err != nil || response == nil {
		return nil
	}
	body, _ := io.ReadAll(io.LimitReader(response.Body, 4<<20))
	_ = response.Body.Close()
	return body
}

func encodeJSPBFields(raw []byte) ([]byte, error) {
	var fields []json.RawMessage
	if err := json.Unmarshal(raw, &fields); err != nil {
		return nil, err
	}
	var output []byte
	for index, field := range fields {
		number := uint64(index + 1)
		trimmed := bytes.TrimSpace(field)
		if len(trimmed) == 0 || string(trimmed) == "null" {
			continue
		}
		switch trimmed[0] {
		case '"':
			var text string
			if err := json.Unmarshal(trimmed, &text); err != nil {
				return nil, err
			}
			output = appendVarint(output, number<<3|2)
			output = appendVarint(output, uint64(len(text)))
			output = append(output, text...)
		case 't', 'f':
			output = appendVarint(output, number<<3)
			if trimmed[0] == 't' {
				output = appendVarint(output, 1)
			} else {
				output = appendVarint(output, 0)
			}
		default:
			var value int64
			if err := json.Unmarshal(trimmed, &value); err != nil {
				return nil, fmt.Errorf("字段 %d 不是整数: %s", number, trimmed)
			}
			output = appendVarint(output, number<<3)
			output = appendVarint(output, uint64(value))
		}
	}
	return output, nil
}

func appendVarint(output []byte, value uint64) []byte {
	for value >= 0x80 {
		output = append(output, byte(value)|0x80)
		value >>= 7
	}
	return append(output, byte(value))
}

func (runtime *goWAARuntime) createChallenge(ctx context.Context, refresh []string) (waa.Challenge, error) {
	requestBody := []string{waaRequestKey}
	requestBody = append(requestBody, refresh...)
	body, _ := json.Marshal(requestBody)
	headers, err := runtime.rpcHeaders(waaAPIKey)
	if err != nil {
		return waa.Challenge{}, err
	}
	response, err := runtime.do(ctx, http.MethodPost, waaCreateURL, body, headers)
	if err != nil {
		return waa.Challenge{}, fmt.Errorf("调用 Waa/Create: %w", err)
	}
	defer response.Body.Close()
	raw, err := io.ReadAll(response.Body)
	if err != nil {
		return waa.Challenge{}, err
	}
	if response.StatusCode != http.StatusOK {
		return waa.Challenge{}, fmt.Errorf("Waa/Create 返回 HTTP %d: %s", response.StatusCode, strings.TrimSpace(string(raw)))
	}
	return waa.ParseChallenge(raw)
}

func (runtime *goWAARuntime) loadInterpreter(ctx context.Context, challenge waa.Challenge) (string, error) {
	if challenge.InterpreterJavaScript != "" {
		if hash := waa.InterpreterHash([]byte(challenge.InterpreterJavaScript)); hash != challenge.InterpreterHash {
			return "", fmt.Errorf("WAA 解释器摘要不一致 expected=%s actual=%s", challenge.InterpreterHash, hash)
		}
		return challenge.InterpreterJavaScript, nil
	}
	if runtime.interpreterHash == challenge.InterpreterHash && runtime.interpreter != "" {
		return runtime.interpreter, nil
	}
	path := filepath.Join(runtime.cacheDirectory, challenge.InterpreterHash+".js")
	if cached, err := os.ReadFile(path); err == nil && waa.InterpreterHash(cached) == challenge.InterpreterHash {
		return string(cached), nil
	}
	headers := http.Header{}
	headers.Set("Accept", "*/*")
	headers.Set("Referer", aiStudioOrigin+"/")
	headers.Set("Sec-Fetch-Dest", "script")
	headers.Set("Sec-Fetch-Mode", "no-cors")
	headers.Set("Sec-Fetch-Site", "cross-site")
	response, err := runtime.do(ctx, http.MethodGet, challenge.InterpreterURL, nil, headers)
	if err != nil {
		return "", fmt.Errorf("下载 WAA 解释器: %w", err)
	}
	defer response.Body.Close()
	data, err := io.ReadAll(response.Body)
	if err != nil {
		return "", err
	}
	if response.StatusCode != http.StatusOK {
		return "", fmt.Errorf("下载 WAA 解释器返回 HTTP %d", response.StatusCode)
	}
	if hash := waa.InterpreterHash(data); hash != challenge.InterpreterHash {
		return "", fmt.Errorf("WAA 解释器摘要不一致 expected=%s actual=%s", challenge.InterpreterHash, hash)
	}
	if err := os.MkdirAll(runtime.cacheDirectory, 0o755); err == nil {
		_ = os.WriteFile(path, data, 0o644)
	}
	return string(data), nil
}

func (runtime *goWAARuntime) startVM(ctx context.Context, challenge waa.Challenge) (*waa.Runtime, error) {
	interpreter, err := runtime.loadInterpreter(ctx, challenge)
	if err != nil {
		return nil, err
	}
	if _, seen := waaInterpreterHashes.LoadOrStore(challenge.InterpreterHash, true); !seen {
		slog.Info("WAA 解释器版本", "hash", challenge.InterpreterHash, "url", challenge.InterpreterURL)
	}
	if runtime.interpreterHash != "" && runtime.interpreterHash != challenge.InterpreterHash {
		slog.Warn("WAA 解释器版本变化", "previous", runtime.interpreterHash, "current", challenge.InterpreterHash)
	}
	runtime.interpreterHash, runtime.interpreter = challenge.InterpreterHash, interpreter
	cookie, _ := documentCookieAt(runtime.cookies(), runtime.pageURL, time.Now())
	profile := runtime.profile
	location, err := time.LoadLocation(profile.TimeZone)
	if err != nil {
		location = time.Local
	}
	profile.Document = map[string]any{"cookie": cookie, "lastModified": runtime.pageLoaded.In(location).Format("01/02/2006 15:04:05")}
	var loadTime time.Time
	if dur, ok := numberValue(profile.Navigation["loadEventEnd"]); ok && !profile.NavigationStart.IsZero() {
		loadTime = profile.NavigationStart.Add(time.Duration(dur) * time.Millisecond)
	}
	return waa.NewRuntime(ctx, waa.Options{
		Challenge:   challenge,
		Interpreter: interpreter,
		Profile:     profile,
		LoadImage:   runtime.loadImage,
		LoadFrame:   runtime.loadFrame,
		Pointer:     runtime.pointer,
		Rhythm:      runtime.rhythm,
		Start:       loadTime,
	})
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

func (runtime *goWAARuntime) loadImage(address string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	headers := http.Header{}
	headers.Set("Accept", "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8,*/*;q=0.5")
	headers.Set("Referer", aiStudioOrigin+"/")
	headers.Set("Sec-Fetch-Dest", "image")
	headers.Set("Sec-Fetch-Mode", "no-cors")
	headers.Set("Sec-Fetch-Site", "same-origin")
	headers.Set("Priority", "u=5, i")
	response, err := runtime.do(ctx, http.MethodGet, address, nil, headers)
	if err != nil {
		return false
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(response.Body, 4<<20))
	return response.StatusCode == http.StatusOK && strings.HasPrefix(response.Header.Get("Content-Type"), "image/") && len(body) > 0
}

func (runtime *goWAARuntime) loadFrame(address string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	headers := http.Header{}
	headers.Set("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
	headers.Set("Upgrade-Insecure-Requests", "1")
	headers.Set("Referer", aiStudioOrigin+"/")
	headers.Set("Sec-Fetch-Dest", "iframe")
	headers.Set("Sec-Fetch-Mode", "navigate")
	headers.Set("Sec-Fetch-Site", "cross-site")
	headers.Set("Priority", "u=4")
	response, err := runtime.do(ctx, http.MethodGet, address, nil, headers)
	if err != nil {
		return false
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 1<<20))
	_ = response.Body.Close()
	return response.StatusCode >= 200 && response.StatusCode < 400
}

func (runtime *goWAARuntime) currentVM(ctx context.Context, force bool) (*waa.Runtime, error) {
	if runtime.closed {
		return nil, errors.New("SpiderMonkey WAA runtime 已关闭")
	}
	if !force && runtime.vm != nil && time.Now().Before(runtime.vmExpires) {
		return runtime.vm, nil
	}
	if runtime.options.RefreshCookies != nil {
		if err := runtime.options.RefreshCookies(ctx); err != nil {
			return nil, err
		}
	}
	var refresh []string
	if runtime.vm != nil {
		previous, err := runtime.vm.RefreshSnapshot(ctx)
		if err != nil {
			previous = "E:UCE"
		}
		refresh = []string{runtime.interpreterHash, previous}
	}
	challenge, err := runtime.createChallenge(ctx, refresh)
	if err != nil {
		return nil, err
	}
	vm, err := runtime.startVM(ctx, challenge)
	if err != nil {
		return nil, err
	}
	if err := vm.Settle(ctx); err != nil {
		vm.Close()
		return nil, err
	}
	if runtime.vm != nil {
		runtime.vm.Close()
	}
	runtime.vm = vm
	runtime.scheduleRefresh()
	return vm, nil
}

func (runtime *goWAARuntime) Proof(ctx context.Context, digest string, prompt string) (string, error) {
	runtime.vmMu.Lock()
	defer runtime.vmMu.Unlock()
	vm, err := runtime.currentVM(ctx, false)
	if err != nil {
		return "", err
	}
	if err := vm.Activate(ctx); err != nil {
		return "", err
	}
	proof, err := vm.Proof(ctx, digest, prompt)
	if err != nil {
		return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
	}
	if !strings.HasPrefix(proof, "!") {
		return "", errors.New("fresh WAA proof 前缀无效")
	}
	return proof, nil
}

func (runtime *goWAARuntime) RunProof(ctx context.Context, digest string, prompt string) (string, error) {
	runtime.vmMu.Lock()
	defer runtime.vmMu.Unlock()
	vm, err := runtime.currentVM(ctx, false)
	if err != nil {
		return "", err
	}
	proof, err := vm.RunProof(ctx, digest, prompt)
	if err != nil {
		return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
	}
	if !strings.HasPrefix(proof, "!") {
		return "", errors.New("fresh WAA proof 前缀无效")
	}
	runtime.running = vm
	return proof, nil
}

func (runtime *goWAARuntime) SubmitProof(ctx context.Context, digest string, result string, rounds int) (string, error) {
	runtime.vmMu.Lock()
	defer runtime.vmMu.Unlock()
	vm, err := runtime.currentVM(ctx, false)
	if err != nil {
		return "", err
	}
	proof, err := vm.SubmitProof(ctx, digest, result, rounds)
	if err != nil {
		return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
	}
	if !strings.HasPrefix(proof, "!") {
		return "", errors.New("fresh WAA proof 前缀无效")
	}
	runtime.running = vm
	return proof, nil
}

func (runtime *goWAARuntime) RerunProof(ctx context.Context, digest string, rounds int) (string, error) {
	runtime.vmMu.Lock()
	defer runtime.vmMu.Unlock()
	vm, err := runtime.currentVM(ctx, false)
	if err != nil {
		return "", err
	}
	proof, err := vm.RerunProof(ctx, digest, rounds)
	if err != nil {
		return "", fmt.Errorf("生成 fresh WAA proof: %w", err)
	}
	if !strings.HasPrefix(proof, "!") {
		return "", errors.New("fresh WAA proof 前缀无效")
	}
	runtime.running = vm
	return proof, nil
}

func (runtime *goWAARuntime) ProtocolHeaders(ctx context.Context) (http.Header, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return runtime.headers.Clone(), nil
}

func (runtime *goWAARuntime) PageCatalog() camoufoxnative.PageCatalog {
	return runtime.pageCatalog
}

type runningBody struct {
	io.ReadCloser
	vm   *waa.Runtime
	once sync.Once
}

func (body *runningBody) Read(p []byte) (int, error) {
	n, err := body.ReadCloser.Read(p)
	if n > 0 && body.vm != nil {
		body.vm.Streamed()
	}
	return n, err
}

func (body *runningBody) Close() error {
	body.once.Do(func() {
		if body.vm != nil {
			go body.vm.Replaced(context.Background())
		}
	})
	return body.ReadCloser.Close()
}

func (runtime *goWAARuntime) SendProtected(ctx context.Context, rawURL string, headers http.Header, body []byte) (*camoufoxnative.ProtectedResponse, error) {
	request := headers.Clone()
	request.Set("Accept", "*/*")
	request.Set("Referer", aiStudioOrigin+"/")
	request.Set("Origin", aiStudioOrigin)
	request.Set("Sec-Fetch-Dest", "empty")
	request.Set("Sec-Fetch-Mode", "cors")
	request.Set("Sec-Fetch-Site", "same-site")
	request.Del("Cookie")

	var running *waa.Runtime
	if strings.HasSuffix(rawURL, "/GenerateContent") {
		runtime.vmMu.Lock()
		running, runtime.running = runtime.running, nil
		runtime.vmMu.Unlock()
	}

	if followUp, ok := camoufoxnative.FollowUpFrom(ctx); ok {
		companion := request.Clone()
		companion.Del("Priority")
		time.AfterFunc(followUp.Delay, func() {
			runtime.drain(runtime.do(context.WithoutCancel(ctx), http.MethodPost, followUp.URL, followUp.Body, companion))
		})
	}

	sendCtx := ctx
	if onSent := camoufoxnative.ProtectedSent(ctx); onSent != nil {
		sendCtx = withRequestWroteHeaders(sendCtx, onSent)
	}
	response, err := runtime.do(sendCtx, http.MethodPost, rawURL, body, request)
	if err != nil {
		return nil, err
	}
	if running == nil {
		return &camoufoxnative.ProtectedResponse{StatusCode: response.StatusCode, Header: response.Header, Body: response.Body}, nil
	}
	go running.Replaced(context.Background())
	return &camoufoxnative.ProtectedResponse{
		StatusCode: response.StatusCode,
		Header:     response.Header,
		Body:       &runningBody{ReadCloser: response.Body, vm: running},
	}, nil
}

func (runtime *goWAARuntime) StorageState(ctx context.Context) (StorageState, error) {
	if err := ctx.Err(); err != nil {
		return StorageState{}, err
	}
	state := StorageState{Cookies: runtime.cookies().Cookies}
	if err := state.Validate(); err != nil {
		return StorageState{}, err
	}
	return state, nil
}

func (runtime *goWAARuntime) StorageCookies(ctx context.Context) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return json.Marshal(runtime.cookies().Cookies)
}

func (runtime *goWAARuntime) MergeSetCookieHeaders(_ context.Context, headers []string, requestURL string) error {
	runtime.storageMu.Lock()
	defer runtime.storageMu.Unlock()
	return runtime.storage.MergeSetCookieHeaders(headers, requestURL, time.Now())
}

func (runtime *goWAARuntime) State() camoufoxnative.State {
	return camoufoxnative.State{
		PID:       os.Getpid(),
		PageURL:   runtime.pageURL,
		UserAgent: runtime.userAgent,
		Headers:   runtime.headers.Clone(),
	}
}

func (runtime *goWAARuntime) Close() error {
	runtime.vmMu.Lock()
	defer runtime.vmMu.Unlock()
	runtime.closed = true
	if runtime.refreshTimer != nil {
		runtime.refreshTimer.Stop()
	}
	if runtime.incidentsTimer != nil {
		runtime.incidentsTimer.Stop()
	}
	if runtime.vm != nil {
		runtime.vm.Close()
		runtime.vm = nil
	}
	if runtime.client != nil && !runtime.clientHandedOff.Load() {
		runtime.client.CloseIdleConnections()
	}
	return nil
}
