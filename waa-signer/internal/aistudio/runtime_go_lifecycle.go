package aistudio

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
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

	// refreshMu 串行化 VM 刷新流程（网络与启动期间不持有 vmMu），锁序：refreshMu -> vmMu
	refreshMu       sync.Mutex
	vmMu            sync.Mutex
	vm              *waa.Runtime
	vmExpires       time.Time
	interpreterHash string
	interpreter     string
	closed          bool
	refreshTimer    *time.Timer
	incidentsTimer  *time.Timer
	followUpTimers  map[*time.Timer]struct{}
	lifecycleCtx    context.Context
	lifecycleCancel context.CancelFunc
	pointer         *waa.Pointer
	rhythm          rhythm.Rhythm
	running         *waa.Runtime

	clientHandedOff atomic.Bool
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

	bgCtx, bgCancel := context.WithCancel(ctx)
	defer bgCancel()

	type loggingContext struct {
		extension string
		body      []byte
		err       error
	}
	loggingDone := make(chan loggingContext, 1)
	go func() {
		extension, body, err := runtime.loggingContextHeader(bgCtx, apiKey, visitID)
		loggingDone <- loggingContext{extension, body, err}
	}()

	type catalogResult struct {
		tier   []byte
		models []byte
	}
	catalogDone := make(chan catalogResult, 1)
	go func() {
		tier := runtime.sendPageRPCs(bgCtx, apiKey, visitID, "", pageCatalogStartupRPCs[:1])[0]
		models := runtime.sendPageRPCs(bgCtx, apiKey, visitID, "", pageCatalogStartupRPCs[1:])[0]
		catalogDone <- catalogResult{tier: tier, models: models}
	}()

	pageDone := make(chan struct{})
	go func() {
		runtime.sendPageRPCs(bgCtx, apiKey, visitID, "", pageStartupRPCs)
		close(pageDone)
	}()

	challenge, err := runtime.createChallenge(ctx, nil)
	if err != nil {
		bgCancel()
	}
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
		runtime.sendPageRPCs(bgCtx, apiKey, visitID, extension, pageFollowupRPCs)
		close(followupDone)
	}()
	vm, err := runtime.startVM(ctx, challenge)
	if err != nil {
		bgCancel()
	}
	<-followupDone
	if err != nil {
		return err
	}
	if err := vm.Settle(ctx); err != nil {
		vm.Close()
		return err
	}
	runtime.vmMu.Lock()
	if runtime.closed {
		runtime.vmMu.Unlock()
		vm.Close()
		return errors.New("SpiderMonkey WAA runtime 已关闭")
	}
	runtime.vm = vm
	runtime.scheduleRefreshLocked()
	runtime.scheduleIncidentsLocked(time.Now().Add(incidentsPollInterval), apiKey, visitID, extension)
	runtime.vmMu.Unlock()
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

func (runtime *goWAARuntime) scheduleIncidentsLocked(at time.Time, apiKey string, visitID string, extension string) {
	if runtime.incidentsTimer != nil {
		runtime.incidentsTimer.Stop()
	}
	runtime.incidentsTimer = time.AfterFunc(time.Until(at), func() {
		runtime.vmMu.Lock()
		if runtime.closed {
			runtime.vmMu.Unlock()
			return
		}
		bgBase := runtime.lifecycleCtx
		if bgBase == nil {
			bgBase = context.Background()
		}
		runtime.scheduleIncidentsLocked(at.Add(incidentsPollInterval), apiKey, visitID, extension)
		runtime.vmMu.Unlock()
		bgCtx, cancel := context.WithTimeout(bgBase, 20*time.Second)
		defer cancel()
		runtime.sendPageRPCs(bgCtx, apiKey, visitID, extension, []pageRPC{{"ListIncidentsHistory", "[]"}})
	})
}

func (runtime *goWAARuntime) scheduleRefreshLocked() {
	runtime.vmExpires = time.Now().Add(waaLifetime)
	runtime.scheduleRefreshAfterLocked(waaLifetime)
}

func (runtime *goWAARuntime) scheduleRefreshAfterLocked(delay time.Duration) {
	if runtime.refreshTimer != nil {
		runtime.refreshTimer.Stop()
	}
	runtime.refreshTimer = time.AfterFunc(delay, func() {
		runtime.vmMu.Lock()
		if runtime.closed {
			runtime.vmMu.Unlock()
			return
		}
		bgBase := runtime.lifecycleCtx
		if bgBase == nil {
			bgBase = context.Background()
		}
		runtime.vmMu.Unlock()
		ctx, cancel := context.WithTimeout(bgBase, vmRefreshTimeout)
		defer cancel()
		if _, err := runtime.ensureVM(ctx, true); err != nil {
			runtime.vmMu.Lock()
			if !runtime.closed {
				slog.Warn(
					"WAA SpiderMonkey VM 刷新失败，稍后重试",
					"error", err,
					"retry_after", vmRefreshRetryInterval.String(),
				)
				runtime.scheduleRefreshAfterLocked(vmRefreshRetryInterval)
			}
			runtime.vmMu.Unlock()
		}
	})
}

func reportGoStartup(options camoufoxnative.Options, stage camoufoxnative.StartupStage) {
	if options.StartupProgress != nil {
		options.StartupProgress(stage)
	}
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
	lifecycleCtx, lifecycleCancel := context.WithCancel(context.Background())
	runtime := &goWAARuntime{
		options:         options,
		client:          client,
		storage:         storage,
		lifecycleCtx:    lifecycleCtx,
		lifecycleCancel: lifecycleCancel,
	}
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

func (runtime *goWAARuntime) loadInterpreter(ctx context.Context, challenge waa.Challenge) (string, error) {
	if challenge.InterpreterJavaScript != "" {
		if hash := waa.InterpreterHash([]byte(challenge.InterpreterJavaScript)); hash != challenge.InterpreterHash {
			return "", fmt.Errorf("WAA 解释器摘要不一致 expected=%s actual=%s", challenge.InterpreterHash, hash)
		}
		return challenge.InterpreterJavaScript, nil
	}
	runtime.vmMu.Lock()
	cachedHash, cachedInterp := runtime.interpreterHash, runtime.interpreter
	runtime.vmMu.Unlock()
	if cachedHash == challenge.InterpreterHash && cachedInterp != "" {
		return cachedInterp, nil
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
	runtime.vmMu.Lock()
	previousHash := runtime.interpreterHash
	runtime.interpreterHash, runtime.interpreter = challenge.InterpreterHash, interpreter
	runtime.vmMu.Unlock()
	if previousHash != "" && previousHash != challenge.InterpreterHash {
		slog.Warn("WAA 解释器版本变化", "previous", previousHash, "current", challenge.InterpreterHash)
	}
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

// ensureVM 在不长时间持有 vmMu 的前提下串行完成 VM 刷新，避免阻塞 Close 或并发请求
func (runtime *goWAARuntime) ensureVM(ctx context.Context, force bool) (*waa.Runtime, error) {
	runtime.vmMu.Lock()
	if runtime.closed {
		runtime.vmMu.Unlock()
		return nil, errors.New("SpiderMonkey WAA runtime 已关闭")
	}
	if !force && runtime.vm != nil && time.Now().Before(runtime.vmExpires) {
		vm := runtime.vm
		runtime.vmMu.Unlock()
		return vm, nil
	}
	runtime.vmMu.Unlock()

	runtime.refreshMu.Lock()
	defer runtime.refreshMu.Unlock()

	runtime.vmMu.Lock()
	if runtime.closed {
		runtime.vmMu.Unlock()
		return nil, errors.New("SpiderMonkey WAA runtime 已关闭")
	}
	if !force && runtime.vm != nil && time.Now().Before(runtime.vmExpires) {
		vm := runtime.vm
		runtime.vmMu.Unlock()
		return vm, nil
	}
	oldVM := runtime.vm
	prevHash := runtime.interpreterHash
	runtime.vmMu.Unlock()

	if runtime.options.RefreshCookies != nil {
		if err := runtime.options.RefreshCookies(ctx); err != nil {
			return nil, err
		}
	}
	var refresh []string
	if oldVM != nil {
		previous, err := oldVM.RefreshSnapshot(ctx)
		if err != nil {
			previous = "E:UCE"
		}
		refresh = []string{prevHash, previous}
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

	runtime.vmMu.Lock()
	if runtime.closed {
		runtime.vmMu.Unlock()
		vm.Close()
		return nil, errors.New("SpiderMonkey WAA runtime 已关闭")
	}
	prev := runtime.vm
	runtime.vm = vm
	runtime.scheduleRefreshLocked()
	runtime.vmMu.Unlock()

	if prev != nil {
		prev.Close()
	}
	return vm, nil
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
	if runtime.lifecycleCancel != nil {
		runtime.lifecycleCancel()
	}
	if runtime.refreshTimer != nil {
		runtime.refreshTimer.Stop()
	}
	if runtime.incidentsTimer != nil {
		runtime.incidentsTimer.Stop()
	}
	for timer := range runtime.followUpTimers {
		timer.Stop()
	}
	clear(runtime.followUpTimers)
	if runtime.vm != nil {
		runtime.vm.Close()
		runtime.vm = nil
	}
	if runtime.client != nil && !runtime.clientHandedOff.Load() {
		runtime.client.CloseIdleConnections()
	}
	return nil
}
