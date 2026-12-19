package camoufoxnative

import (
	_ "embed"
	"encoding/json"
	"math"
	"slices"
	"strings"
	"sync"
)

// windowsWebGLJSON 为 Camoufox 官方 WebGL 数据中支持 WebGL2 的 Windows 条目及其权重
//
//go:embed windows_webgl.json
var windowsWebGLJSON []byte

type windowsWebGLProfile struct {
	Weight float64        `json:"weight"`
	Config map[string]any `json:"config"`
}

var windowsWebGLProfiles = sync.OnceValue(func() []windowsWebGLProfile {
	var profiles []windowsWebGLProfile
	if err := json.Unmarshal(windowsWebGLJSON, &profiles); err != nil {
		panic(err)
	}
	return profiles
})

// windowsWebGL1RequiredExtensions 与 windowsWebGL2RequiredExtensions 为 Firefox 159 Windows ANGLE D3D11 必有扩展
var (
	windowsWebGL1RequiredExtensions = []string{"EXT_clip_control", "EXT_depth_clamp", "EXT_polygon_offset_clamp", "EXT_texture_mirror_clamp_to_edge"}
	windowsWebGL2RequiredExtensions = []string{"EXT_clip_control", "EXT_depth_clamp", "EXT_polygon_offset_clamp", "EXT_texture_mirror_clamp_to_edge", "EXT_texture_norm16"}
)

// ensureWebGLExtensions 在已保存指纹的 WebGL 扩展列表中补齐缺失的必有扩展并按 Firefox 大小写不敏感顺序排列
func ensureWebGLExtensions(config map[string]any, key string, required []string) {
	exts := fontList(config[key])
	if len(exts) == 0 {
		return
	}
	missing := false
	for _, req := range required {
		if !slices.Contains(exts, req) {
			missing = true
			break
		}
	}
	if !missing {
		return
	}
	updated := slices.Clone(exts)
	for _, req := range required {
		if !slices.Contains(updated, req) {
			updated = append(updated, req)
		}
	}
	slices.SortFunc(updated, func(a, b string) int {
		return strings.Compare(strings.ToLower(a), strings.ToLower(b))
	})
	config[key] = updated
}

// inferDisplayScale 从已知 Windows 桌面屏幕分辨率推算缺失的 devicePixelRatio，未匹配时取 1
func inferDisplayScale(width, height int) float64 {
	for _, item := range firefoxDisplays {
		if item.value.width == width && item.value.height == height {
			return 1
		}
	}
	for _, item := range firefoxDisplays {
		for _, scale := range item.value.scales {
			if int(math.Round(float64(item.value.width)/scale.value)) == width && int(math.Round(float64(item.value.height)/scale.value)) == height {
				return scale.value
			}
		}
	}
	return 1
}

// normalizeLegacyDisplay 为缺失 devicePixelRatio 或内窗尺寸的已保存指纹补齐窗口几何，保留原有屏幕分辨率
func normalizeLegacyDisplay(config map[string]any) {
	width, _ := integer(config, "screen.width")
	height, _ := integer(config, "screen.height")
	if width == 0 || height == 0 {
		return
	}
	scale, hasDPR := number(config["window.devicePixelRatio"])
	if !hasDPR || scale <= 0 {
		scale = inferDisplayScale(width, height)
		config["window.devicePixelRatio"] = scale
	}
	_, hasInnerW := integer(config, "window.innerWidth")
	_, hasInnerH := integer(config, "window.innerHeight")
	if hasInnerW && hasInnerH {
		return
	}
	border := windowBorder(config)
	availHeight := height - firefoxTaskbar
	outerW, _ := integer(config, "window.outerWidth")
	outerH, _ := integer(config, "window.outerHeight")
	sx, hasSX := integer(config, "window.screenX")
	sy, hasSY := integer(config, "window.screenY")
	if outerW == width && (!hasSX || sx == 0) && (!hasSY || sy == 0) {
		config["window.screenX"], config["window.screenY"] = -border, -border
		config["window.outerWidth"], config["window.outerHeight"] = width+2*border, availHeight+2*border
		config["window.innerWidth"] = width
		config["window.innerHeight"] = availHeight + 2*border - int(math.Round(85+18/scale))
		return
	}
	if !hasInnerW && outerW > 0 {
		config["window.innerWidth"] = max(1, outerW-2*border)
	}
	if !hasInnerH && outerH > 0 {
		config["window.innerHeight"] = max(1, outerH-int(math.Round(83+11/scale)))
	}
}

func integer(config map[string]any, key string) (int, bool) {
	value, ok := number(config[key])
	return int(value), ok
}

// reportAvailArea 按 Firefox 159 在 Windows 上的指纹保护写入可用区域：宽为屏幕宽，高为屏幕高减 firefoxTaskbar
func reportAvailArea(config map[string]any) {
	width, _ := integer(config, "screen.width")
	height, _ := integer(config, "screen.height")
	if width == 0 || height == 0 {
		return
	}
	config["screen.availWidth"] = width
	config["screen.availHeight"] = height - firefoxTaskbar
}

// windowBorder 返回 Firefox 窗口 9 个物理像素边框按 devicePixelRatio 折算的 CSS 像素数，没有 devicePixelRatio 时为 0
func windowBorder(config map[string]any) int {
	ratio, ok := number(config["window.devicePixelRatio"])
	if !ok || ratio <= 0 {
		return 0
	}
	return int(math.Round(9 / ratio))
}

// windowsTaskbarMin 是 Windows 任务栏以 DIP 计的最小高度（Windows 10）
const windowsTaskbarMin = 40

// clampWindowDimensions 约束两个方向上 inner <= outer，且 outer 不超过 Windows 工作区加两侧边框
// 工作区宽为屏幕宽，高最多为屏幕高减 windowsTaskbarMin
func clampWindowDimensions(config map[string]any) {
	border := windowBorder(config)
	for _, axis := range []string{"Width", "Height"} {
		screen, _ := integer(config, "screen."+strings.ToLower(axis))
		outer, _ := integer(config, "window.outer"+axis)
		inner, _ := integer(config, "window.inner"+axis)
		outerCap := 0
		if screen != 0 {
			outerCap = screen + 2*border
			if axis == "Height" {
				outerCap -= windowsTaskbarMin
			}
		}
		if outer != 0 && outerCap != 0 && outer > outerCap {
			chrome := 0
			if inner != 0 {
				chrome = max(0, outer-inner)
			}
			config["window.outer"+axis] = outerCap
			outer = outerCap
			if inner != 0 {
				inner = max(1, outerCap-chrome)
				config["window.inner"+axis] = inner
			}
		}
		if inner != 0 && outer != 0 && inner > outer {
			config["window.inner"+axis] = outer
		}
	}
}

// clampWindowPosition 保证窗口除两侧边框外位于 Windows 工作区内：水平在屏幕内，垂直底边不超过屏幕高减 windowsTaskbarMin 加边框
func clampWindowPosition(config map[string]any) {
	border := windowBorder(config)
	for axis, key := range map[string]string{"Width": "window.screenX", "Height": "window.screenY"} {
		screen, _ := integer(config, "screen."+strings.ToLower(axis))
		outer, _ := integer(config, "window.outer"+axis)
		position, ok := integer(config, key)
		if !ok || screen == 0 || outer == 0 {
			continue
		}
		limit := screen - outer + border
		if axis == "Height" {
			limit -= windowsTaskbarMin
		}
		config[key] = max(-border, min(position, limit))
	}
}
