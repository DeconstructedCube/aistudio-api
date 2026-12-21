package camoufoxnative

import (
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/rhythm"
)

var firefoxVersionPattern = regexp.MustCompile(`\b1[0-9]{2}\.0\b`)

const camoufoxFirefoxMajor = 159

type savedFingerprint struct {
	FirefoxVersion int             `json:"firefox_version"`
	Locale         string          `json:"locale"`
	Timezone       string          `json:"timezone"`
	Config         map[string]any  `json:"config"`
	Rhythm         *rhythm.Rhythm  `json:"rhythm,omitempty"`
	Profile        *AccountProfile `json:"profile,omitempty"`
}

// fingerprintMu 串行化账户指纹文件的读写
var fingerprintMu sync.Mutex

func buildCamoufoxConfig(ffVersion int, locale string, timezone string) (map[string]any, error) {
	config, _, err := buildCamoufoxConfigAndProfile(ffVersion, locale, timezone)
	return config, err
}

// buildCamoufoxConfigAndProfile 按硬件档位联合生成 Windows Firefox 指纹与配套账户持久化行为特征
func buildCamoufoxConfigAndProfile(ffVersion int, locale string, timezone string) (map[string]any, AccountProfile, error) {
	locale = normalizeLocale(locale)
	version := fmt.Sprintf("%d.0", ffVersion)
	userAgent := fmt.Sprintf("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:%s) Gecko/20100101 Firefox/%s", version, version)
	hw := sampleWindowsHardware()
	config := map[string]any{
		"navigator.userAgent":           userAgent,
		"navigator.appVersion":          "5.0 (Windows)",
		"navigator.oscpu":               "Windows NT 10.0; Win64; x64",
		"navigator.platform":            "Win32",
		"navigator.hardwareConcurrency": hw.threads,
		"screen.colorDepth":             24,
		"screen.pixelDepth":             24,
		"headers.User-Agent":            userAgent,
	}
	if hw.touchPoints > 0 {
		config["navigator.maxTouchPoints"] = hw.touchPoints
	}
	chromeHeight := windowsChromeHeight
	if hw.bookmarksToolbar {
		chromeHeight = windowsBookmarksChromeHeight
	}
	applyWindowsDisplayGeometry(config, hw.display, hw.scale, chromeHeight)
	config["showcursor"] = false
	config["fonts"] = windowsFontSubset(locale)
	config["AudioContext:sampleRate"] = hw.audioSampleRate
	config["AudioContext:maxChannelCount"] = hw.audioMaxChannels
	maps.Copy(config, hw.webgl)
	maps.Copy(config, mediaDevicesMap(hw.mediaCounts))
	applyLocaleTimezone(config, locale, timezone)
	normalizeCamoufoxConfig(config)
	return config, newAccountProfile(hw.frameRate, hw.bookmarksToolbar, hw.audioSampleRate, hw.audioMaxChannels), nil
}

// loadAccountCamoufoxConfig 读取或首次生成账户指纹，按当前版本与区域补齐规范化后按需落盘
func loadAccountCamoufoxConfig(storageStatePath string, ffVersion int, locale string, timezone string) (map[string]any, error) {
	locale = normalizeLocale(locale)
	timezone = strings.TrimSpace(timezone)
	if timezone == "" {
		timezone = "UTC"
	}
	path := filepath.Join(filepath.Dir(storageStatePath), "camoufox-fingerprint.json")
	fingerprintMu.Lock()
	defer fingerprintMu.Unlock()
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		config, profile, buildErr := buildCamoufoxConfigAndProfile(ffVersion, locale, timezone)
		if buildErr != nil {
			return nil, buildErr
		}
		account := rhythm.New()
		if writeErr := writeAccountCamoufoxConfig(path, savedFingerprint{FirefoxVersion: ffVersion, Locale: locale, Timezone: timezone, Config: config, Rhythm: &account, Profile: &profile}); writeErr != nil {
			return nil, writeErr
		}
		return config, nil
	}
	if err != nil {
		return nil, fmt.Errorf("读取账户 Camoufox 指纹: %w", err)
	}
	var saved savedFingerprint
	if err := json.Unmarshal(data, &saved); err != nil {
		return nil, fmt.Errorf("解析账户 Camoufox 指纹: %w", err)
	}
	if len(saved.Config) == 0 {
		return nil, fmt.Errorf("账户 Camoufox 指纹为空")
	}
	changed := false
	if saved.Rhythm == nil {
		account := rhythm.New()
		saved.Rhythm = &account
		changed = true
	} else if saved.Rhythm.FillMissing() {
		changed = true
	}
	if saved.FirefoxVersion != ffVersion {
		version := fmt.Sprintf("%d.0", ffVersion)
		for _, key := range []string{"navigator.userAgent", "navigator.appVersion", "headers.User-Agent"} {
			if value, ok := saved.Config[key].(string); ok {
				saved.Config[key] = replaceFirefoxVersion(value, version)
			}
		}
		saved.FirefoxVersion = ffVersion
		changed = true
	}
	if saved.Locale != locale || saved.Timezone != timezone {
		localeChanged := saved.Locale != locale
		applyLocaleTimezone(saved.Config, locale, timezone)
		if localeChanged {
			saved.Config["fonts"] = windowsFontSubset(locale)
		}
		saved.Locale = locale
		saved.Timezone = timezone
		changed = true
	}
	before, err := json.Marshal(saved.Config)
	if err != nil {
		return nil, fmt.Errorf("编码账户 Camoufox 指纹: %w", err)
	}
	normalizeCamoufoxConfig(saved.Config)
	after, err := json.Marshal(saved.Config)
	if err != nil {
		return nil, fmt.Errorf("编码账户 Camoufox 指纹: %w", err)
	}
	if saved.Profile == nil {
		// 已有指纹未记录 Profile 时按无书签栏 85 px 几何生成，补齐时保持 bookmarks_toolbar=false
		profile := newAccountProfile(inferAccountFrameRate(saved.Config), false, drawAudioSampleRate(), drawAudioMaxChannels(false))
		saved.Profile = &profile
		changed = true
	} else if saved.Profile.fillMissing(saved.Config) {
		changed = true
	}
	if changed || string(before) != string(after) {
		if err := writeAccountCamoufoxConfig(path, saved); err != nil {
			return nil, err
		}
	}
	return saved.Config, nil
}

func normalizeLocale(locale string) string {
	locale = strings.TrimSpace(locale)
	if locale == "" {
		return "en-US"
	}
	return locale
}

// LocaleLanguages 返回与真实 Firefox 一致的区域语言优先级列表，非英语账户按 Mozilla 默认规则追加 en-US 与 en 回退
func LocaleLanguages(locale string) []string {
	locale = normalizeLocale(locale)
	language, _, found := strings.Cut(locale, "-")
	var values []string
	if found {
		values = []string{locale, strings.ToLower(language)}
	} else {
		values = []string{locale}
	}
	if !strings.EqualFold(language, "en") {
		values = append(values, "en-US", "en")
	}
	return values
}

// AcceptLanguageHeader 按 Firefox 的权重递减规则生成 Accept-Language 请求头
func AcceptLanguageHeader(locale string) string {
	values := LocaleLanguages(locale)
	parts := make([]string, len(values))
	parts[0] = values[0]
	for i := 1; i < len(values); i++ {
		q := max(1, 10-i)
		parts[i] = fmt.Sprintf("%s;q=0.%d", values[i], q)
	}
	return strings.Join(parts, ",")
}

func localeValues(locale string) []string {
	return LocaleLanguages(locale)
}

// packagedUILocale 将区域标签映射到 Camoufox 159 内置的 7 个界面语言包（en-US、de、fr、ja、ko、zh-CN、zh-TW）
// 防止未打包语种（如 en-GB、en-SG、nl-NL）缺少 chrome://necko/locale/necko.properties 而阻塞 session.new
// 仅影响界面语言包，navigator.language、Accept-Language 与 Intl 仍按原区域标签输出
func packagedUILocale(locale string) string {
	language, region, _ := strings.Cut(strings.TrimSpace(locale), "-")
	switch strings.ToLower(language) {
	case "zh":
		switch strings.ToUpper(region) {
		case "TW", "HK", "MO":
			return "zh-TW"
		default:
			return "zh-CN"
		}
	case "de":
		return "de"
	case "fr":
		return "fr"
	case "ja":
		return "ja"
	case "ko":
		return "ko"
	default:
		return "en-US"
	}
}

// prepareAccountLaunchConfig 调整启动期配置副本的非英语回退语言与无头窗口几何，使负偏移最大化坐标与内窗尺寸自洽
func prepareAccountLaunchConfig(config map[string]any, headless bool) {
	if language, _ := config["navigator.language"].(string); language != "" {
		config["locale:all"] = strings.Join(LocaleLanguages(language), ", ")
	}
	if !headless {
		return
	}
	availW, hasAW := integer(config, "screen.availWidth")
	availH, hasAH := integer(config, "screen.availHeight")
	sx, hasSX := integer(config, "window.screenX")
	sy, hasSY := integer(config, "window.screenY")
	ow, hasOW := integer(config, "window.outerWidth")
	oh, hasOH := integer(config, "window.outerHeight")
	if (hasSX && sx < 0) || (hasSY && sy < 0) {
		if hasAW && hasOW && ow > availW {
			config["window.outerWidth"] = availW
		}
		if hasAH && hasOH && oh > availH {
			config["window.outerHeight"] = availH
		}
		if hasSX && sx < 0 {
			config["window.screenX"] = 0
		}
		if hasSY && sy < 0 {
			config["window.screenY"] = 0
		}
	}
	if hasOW && ow > 0 && hasOH && oh > 0 {
		delete(config, "window.innerWidth")
		delete(config, "window.innerHeight")
	}
}

func applyLocaleTimezone(config map[string]any, locale string, timezone string) {
	language, region, found := strings.Cut(locale, "-")
	config["navigator.language"] = locale
	config["locale:language"] = strings.ToLower(language)
	if found {
		config["locale:region"] = strings.ToUpper(region)
	} else {
		delete(config, "locale:region")
	}
	config["locale:all"] = strings.Join(localeValues(locale), ", ")
	config["timezone"] = timezone
	config["voices"] = windowsVoices(locale)
}

// writeAccountCamoufoxConfig 先写入同目录临时文件并刷盘，再以 os.Rename 替换账户指纹文件
func writeAccountCamoufoxConfig(path string, saved savedFingerprint) error {
	encoded, err := json.Marshal(saved)
	if err != nil {
		return fmt.Errorf("编码账户 Camoufox 指纹: %w", err)
	}
	temporary, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+"-*.tmp")
	if err != nil {
		return fmt.Errorf("创建账户 Camoufox 指纹临时文件: %w", err)
	}
	temporaryPath := temporary.Name()
	defer os.Remove(temporaryPath)
	if _, err := temporary.Write(encoded); err != nil {
		_ = temporary.Close()
		return fmt.Errorf("写入账户 Camoufox 指纹: %w", err)
	}
	if err := temporary.Sync(); err != nil {
		_ = temporary.Close()
		return fmt.Errorf("同步账户 Camoufox 指纹: %w", err)
	}
	if err := temporary.Close(); err != nil {
		return fmt.Errorf("关闭账户 Camoufox 指纹临时文件: %w", err)
	}
	if err := os.Rename(temporaryPath, path); err != nil {
		return fmt.Errorf("写入账户 Camoufox 指纹: %w", err)
	}
	return nil
}

func replaceFirefoxVersion(value, version string) string {
	return firefoxVersionPattern.ReplaceAllString(value, version)
}

// truthy 按官方启动器规则判断 BrowserForge 取值是否写入配置
func truthy(value any) bool {
	switch item := value.(type) {
	case nil:
		return false
	case bool:
		return item
	case int:
		return item != 0
	case float64:
		return item != 0
	case string:
		return item != ""
	case []string:
		return len(item) > 0
	case []any:
		return len(item) > 0
	default:
		return true
	}
}

// normalizeCamoufoxConfig 规范化 Windows 桌面指纹并移除已废弃的 Camoufox 配置键
// 统一修正空值、隐私信号、字体子集、触屏点数（仅允许 5 或 10）、WebGL 硬件渲染与必有扩展、媒体设备与语音
// 可用区域按 Firefox 159 指纹保护口径计算，并将窗口尺寸与位置钳位到主屏工作区
func normalizeCamoufoxConfig(config map[string]any) {
	for key, value := range config {
		derived := strings.HasPrefix(key, "navigator.") || strings.HasPrefix(key, "screen.") ||
			strings.HasPrefix(key, "window.") || strings.HasPrefix(key, "battery:")
		if derived && key != "window.screenX" && key != "window.screenY" && !truthy(value) {
			delete(config, key)
		}
	}
	for _, key := range []string{
		"window.history.length", "canvas:aaOffset", "canvas:aaCapOffset", "canvas:seed", "audio:seed", "fonts:spacing_seed",
		"navigator.doNotTrack", "navigator.globalPrivacyControl",
		"navigator.appCodeName", "navigator.appName", "navigator.languages", "navigator.product",
		"webGl:contextAttributes", "webGl2:contextAttributes", "allowMainWorld",
		"headers.Accept-Encoding", "headers.Accept-Language",
		"battery:charging", "battery:chargingTime", "battery:dischargingTime", "battery:level",
	} {
		delete(config, key)
	}
	language, _ := config["navigator.language"].(string)
	if !windowsFonts(config["fonts"], language) {
		config["fonts"] = windowsFontSubset(language)
	}
	config["fonts"] = withWindowsEssentialFonts(fontList(config["fonts"]))
	if touch, ok := integer(config, "navigator.maxTouchPoints"); ok && touch != 5 && touch != 10 {
		delete(config, "navigator.maxTouchPoints")
	}
	delete(config, "screen.availLeft")
	delete(config, "screen.availTop")
	renderer, hasRenderer := config["webGl:renderer"].(string)
	vendor, _ := config["webGl:vendor"].(string)
	if !hasRenderer || strings.Contains(vendor, "Microsoft") || strings.Contains(renderer, "Microsoft Basic Render Driver") {
		for key := range config {
			if strings.HasPrefix(key, "webGl:") || strings.HasPrefix(key, "webGl2:") {
				delete(config, key)
			}
		}
		maps.Copy(config, windowsWebGLByVendor())
	} else {
		ensureWebGLExtensions(config, "webGl:supportedExtensions", windowsWebGL1RequiredExtensions)
		ensureWebGLExtensions(config, "webGl2:supportedExtensions", windowsWebGL2RequiredExtensions)
	}
	hasMediaDevices := false
	for key := range config {
		hasMediaDevices = hasMediaDevices || strings.HasPrefix(key, "mediaDevices:")
	}
	if !hasMediaDevices {
		maps.Copy(config, windowsMediaDevices())
	} else {
		micros, _ := integer(config, "mediaDevices:micros")
		webcams, _ := integer(config, "mediaDevices:webcams")
		speakers, hasSpeakers := integer(config, "mediaDevices:speakers")
		if hasSpeakers && micros > 0 && webcams > 0 && speakers == 0 {
			config["mediaDevices:speakers"] = 1
		}
	}
	normalizeVoices(config, language)
	reportAvailArea(config)
	normalizeLegacyDisplay(config)
	clampWindowDimensions(config)
	clampWindowPosition(config)
}
