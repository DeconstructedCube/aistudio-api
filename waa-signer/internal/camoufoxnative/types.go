package camoufoxnative

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// ErrAuthenticationRequired 表示隔离账户需要恢复登录
var ErrAuthenticationRequired = errors.New("隔离登录态失效")

var ErrRegionNotSupported = errors.New("AI Studio 不支持当前出口地区，为该账户或全局代理换用支持地区的出口")

var ErrAgeRequirement = errors.New("账户未满足 AI Studio 的年龄要求（年满 18 岁），在 Google 账户中核对生日或完成年龄验证")

var ErrWorkspaceDisabled = errors.New("账户所属的 Google Workspace 没有开放 AI Studio，联系组织管理员开启")

var ErrServiceRestricted = errors.New("Google 已限制该账户使用 AI Studio")

var ErrAccountVerification = errors.New("Google 要求先验证该账户才能继续使用 Gemini API，在官网完成账户验证")

const (
	AvailableRegionsURL    = "https://aistudio.google.com/docs/available-regions"
	AgeRequirementsURL     = "https://aistudio.google.com/docs/troubleshoot-ai-studio#age-requirements"
	WorkspaceURL           = "https://aistudio.google.com/docs/workspace"
	AccountVerificationURL = "https://aistudio.google.com/verify-account"
)

// AccessDenial 是官网拒绝出口或账户使用 AI Studio 的原因与跳转页
type AccessDenial struct {
	Err error
	URL string
}

func (denial *AccessDenial) Error() string {
	return fmt.Sprintf("%v，官网跳转 %s", denial.Err, denial.URL)
}

func (denial *AccessDenial) Unwrap() error {
	return denial.Err
}

// DenialForMessage 返回官网对 GetLoggingContext 403 消息跳转的原因与页面，以及生成请求 403 消息要求验证账户时的验证页面，其他消息返回 nil
func DenialForMessage(message string) *AccessDenial {
	if strings.HasPrefix(message, "Your account must be verified before it can continue using the Gemini API.") {
		return &AccessDenial{Err: ErrAccountVerification, URL: AccountVerificationURL}
	}
	switch message {
	case "Early Access Apps disabled.", "Core data access for Early Access Apps disabled.", "AI Studio app is disabled.":
		return &AccessDenial{Err: ErrWorkspaceDisabled, URL: WorkspaceURL}
	case "Region not supported.":
		return &AccessDenial{Err: ErrRegionNotSupported, URL: AvailableRegionsURL}
	case "Account not supported.":
		return &AccessDenial{Err: ErrAgeRequirement, URL: AgeRequirementsURL}
	}
	return nil
}

// PageDenial 返回 AI Studio 页面载入跳转到的地址对应的拒绝原因，其他地址返回 nil
func PageDenial(location *url.URL) *AccessDenial {
	var reason error
	switch {
	case location.Hostname() == "accounts.google.com" && location.Path == "/info/servicerestricted":
		reason = ErrServiceRestricted
	case location.Hostname() != "aistudio.google.com":
		return nil
	case strings.HasSuffix(location.Path, "/available-regions"):
		reason = ErrRegionNotSupported
	case strings.HasSuffix(location.Path, "/troubleshoot-ai-studio"):
		reason = ErrAgeRequirement
	case strings.HasSuffix(location.Path, "/docs/workspace"):
		reason = ErrWorkspaceDisabled
	default:
		return nil
	}
	return &AccessDenial{Err: reason, URL: location.String()}
}

// StartupStage 表示 WAA runtime 的启动阶段
type StartupStage string

const (
	StartupPreparingBrowser StartupStage = "preparing_browser"
	StartupLaunchingBrowser StartupStage = "launching_browser"
	StartupConnectingBiDi   StartupStage = "connecting_bidi"
	StartupLoadingAIStudio  StartupStage = "loading_ai_studio"
	StartupLocatingWAA      StartupStage = "locating_waa"
	StartupBootstrappingWAA StartupStage = "bootstrapping_waa"
)

// DefaultBootstrapPrompt 是 Options 未指定 BootstrapPrompt 时 WAA bootstrap 写入官网输入框并提交的提示词
const DefaultBootstrapPrompt = "Hello"

// LiveView 占位结构
type LiveView struct{}

// Options 配置单个 AI Studio 账户的 WAA runtime
type Options struct {
	ExecutablePath   string
	StorageStatePath string
	Model            string
	BootstrapPrompt  string
	Locale           string
	Timezone         string
	Proxy            string
	ProxyBypass      string
	Headless         bool
	TemporaryChat    bool
	AuthUser         int
	CacheDirectory   string
	ReadyTimeout     time.Duration
	Log              io.Writer
	StartupProgress  func(StartupStage)
	PageReady        func()
	RefreshCookies   func(context.Context) error
	liveView         bool
}

type prewarmNavigateGateKey struct{}

func WithPrewarmNavigateGate(ctx context.Context, acquire func(context.Context) (func(), error)) context.Context {
	if acquire == nil {
		return ctx
	}
	return context.WithValue(ctx, prewarmNavigateGateKey{}, acquire)
}

func AcquirePrewarmNavigate(ctx context.Context) (func(), error) {
	acquire, _ := ctx.Value(prewarmNavigateGateKey{}).(func(context.Context) (func(), error))
	if acquire == nil {
		return nil, nil
	}
	return acquire(ctx)
}

func (options Options) reportStartup(stage StartupStage) {
	if options.StartupProgress != nil {
		options.StartupProgress(stage)
	}
}

// State 返回 runtime 的当前页面与 bootstrap 结果
type State struct {
	PID         int
	PageURL     string
	PageModel   string
	UserAgent   string
	SnapshotKey string
	Headers     http.Header
}

// ProtectedResponse 表示流式返回的 MakerSuite 响应
type ProtectedResponse struct {
	StatusCode int
	Header     http.Header
	Body       io.ReadCloser
}

// FollowUp 是受保护请求发出 Delay 后以相同请求头发出的伴随请求，响应被丢弃
type FollowUp struct {
	URL   string
	Body  []byte
	Delay time.Duration
}

type followUpKey struct{}

// WithFollowUp 返回携带伴随请求的上下文
func WithFollowUp(ctx context.Context, followUp FollowUp) context.Context {
	return context.WithValue(ctx, followUpKey{}, followUp)
}

// FollowUpFrom 返回上下文中的伴随请求
func FollowUpFrom(ctx context.Context) (FollowUp, bool) {
	followUp, ok := ctx.Value(followUpKey{}).(FollowUp)
	return followUp, ok
}

type protectedSentKey struct{}

// WithProtectedSent 登记受保护请求头写入连接后的回调
func WithProtectedSent(ctx context.Context, onSent func()) context.Context {
	if onSent == nil {
		return ctx
	}
	return context.WithValue(ctx, protectedSentKey{}, onSent)
}

// ProtectedSent 返回受保护请求头写入连接后的回调
func ProtectedSent(ctx context.Context) func() {
	onSent, _ := ctx.Value(protectedSentKey{}).(func())
	return onSent
}

// PageCatalog 是会话页面载入时目录与配置元数据
type PageCatalog struct {
	Logging               []byte
	Tier                  []byte
	Models                []byte
	Bundle                string
	BuildAgency           *bool
	InteractionModels     []string
	InteractionBackground bool
	DefaultModel          string
}

func number(value any) (float64, bool) {
	switch item := value.(type) {
	case float64:
		return item, true
	case int:
		return float64(item), true
	default:
		return 0, false
	}
}
