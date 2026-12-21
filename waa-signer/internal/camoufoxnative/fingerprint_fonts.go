package camoufoxnative

import (
	_ "embed"
	"encoding/binary"
	"encoding/json"
	"io"
	"math/rand/v2"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"unicode/utf16"
)

// windowsProfileJSON 为 Camoufox 官方启动器的 Windows 字体清单
//
//go:embed windows_profile.json
var windowsProfileJSON []byte

// windowsFontPack 为一组常见 Windows 11 或装机软件附加字体及其在桌面用户中的出现比例
type windowsFontPack struct {
	Name  string   `json:"name"`
	Share float64  `json:"share"`
	Fonts []string `json:"fonts"`
}

type windowsProfileData struct {
	Fonts                []string          `json:"fonts"`
	LegacyLocalizedFonts []string          `json:"legacy_localized_fonts"`
	OptionalFontPacks    []windowsFontPack `json:"optional_font_packs"`
}

var windowsProfile = sync.OnceValue(func() windowsProfileData {
	var profile windowsProfileData
	if err := json.Unmarshal(windowsProfileJSON, &profile); err != nil {
		panic(err)
	}
	return profile
})

// windowsFontsJSON 为 Windows 版 Firefox 字体偏好、Camoufox 发行包 Windows 字体的字体族名分组与 Windows 字体替换表
//
//go:embed windows_fonts.json
var windowsFontsJSON []byte

// windowsFontTable 为非 Windows 宿主机按 Windows 规则解析字体所需的偏好、族名分组与替换表
type windowsFontTable struct {
	Prefs       map[string]any    `json:"prefs"`
	Families    [][]string        `json:"families"`
	Substitutes map[string]string `json:"substitutes"`
}

var windowsFontData = sync.OnceValue(func() windowsFontTable {
	var table windowsFontTable
	if err := json.Unmarshal(windowsFontsJSON, &table); err != nil {
		panic(err)
	}
	for key, value := range table.Prefs {
		if number, ok := value.(float64); ok {
			table.Prefs[key] = int(number)
		}
	}
	return table
})

// windowsFontAliases 返回发行包中所在字体文件都带有已声明名称的其他字体族名
func windowsFontAliases(fonts []string) []string {
	declared := map[string]bool{}
	for _, font := range fonts {
		declared[strings.ToLower(font)] = true
	}
	allowed := map[string]bool{}
	var names []string
	for _, family := range windowsFontData().Families {
		hit := slices.ContainsFunc(family, func(name string) bool { return declared[strings.ToLower(name)] })
		for _, name := range family {
			key := strings.ToLower(name)
			if declared[key] {
				continue
			}
			if previous, seen := allowed[key]; seen {
				allowed[key] = previous && hit
				continue
			}
			allowed[key] = hit
			names = append(names, name)
		}
	}
	return slices.DeleteFunc(names, func(name string) bool { return !allowed[strings.ToLower(name)] })
}

// windowsEssentialFonts 为 Windows 字体子集必须包含的字体，含各语言版本 Windows 都预装的东亚界面字体
var windowsEssentialFonts = []string{
	"Arial", "Times New Roman", "Courier New", "Verdana", "Georgia",
	"Trebuchet MS", "Tahoma", "Segoe UI", "Calibri", "Cambria Math",
	"Nirmala UI", "Consolas",
	"Microsoft JhengHei", "Microsoft JhengHei UI", "Microsoft YaHei", "Microsoft YaHei UI", "SimSun", "NSimSun", "PMingLiU-ExtB",
	"Yu Gothic", "Yu Gothic UI", "MS Gothic", "MS PGothic", "MS UI Gothic", "Malgun Gothic", "Segoe UI Emoji", "Segoe UI Symbol",
}

// windowsMarkerFonts 为识别 Windows 系统的标记字体
var windowsMarkerFonts = []string{"Segoe UI", "Tahoma", "Cambria Math", "Nirmala UI"}

// windowsFontSubset 返回完整的 Windows 预装基础字体、该语言的 Windows 补充字体与按桌面占比随机组合的可选字体包；Windows 宿主机按实装字体过滤
func windowsFontSubset(locale string) []string {
	profile := windowsProfile()
	result := make([]string, 0, len(profile.Fonts)+len(windowsMarkerFonts)+32)
	seen := make(map[string]bool, len(profile.Fonts)+48)
	appendUnique := func(list []string) {
		for _, font := range list {
			if !seen[font] {
				seen[font] = true
				result = append(result, font)
			}
		}
	}
	appendUnique(profile.Fonts)
	appendUnique(windowsMarkerFonts)
	appendUnique(localeFonts(locale))
	for _, pack := range profile.OptionalFontPacks {
		if optionalPackAvailable(pack.Fonts) && rand.Float64() < pack.Share {
			appendUnique(pack.Fonts)
		}
	}
	return filterWindowsHostFonts(result)
}

// optionalPackAvailable 检查可选字体包至少半数已在宿主机（Windows）或随包字体（非 Windows）中可用
// 避免单款巧合字体泄漏宿主环境或声明发行包未携带的空字体名
func optionalPackAvailable(fonts []string) bool {
	if len(fonts) == 0 {
		return false
	}
	need := (len(fonts) + 1) / 2
	hits := 0
	if runtime.GOOS == "windows" {
		installed := installedWindowsFonts()
		if len(installed) == 0 {
			return true
		}
		for _, font := range fonts {
			if installed[strings.ToLower(font)] {
				hits++
			}
		}
		return hits >= need
	}
	bundled := map[string]bool{}
	for _, family := range windowsFontData().Families {
		for _, name := range family {
			bundled[strings.ToLower(name)] = true
		}
	}
	for _, font := range fonts {
		if bundled[strings.ToLower(font)] {
			hits++
		}
	}
	return hits >= need
}

// withWindowsEssentialFonts 补全缺失的 Windows 基础预装字体与标记字体，并在 Windows 宿主机按实装字体过滤，避免裁剪发行包声明宿主机不存在的字体
func withWindowsEssentialFonts(fonts []string) []string {
	profile := windowsProfile()
	seen := make(map[string]bool, len(fonts)+len(profile.Fonts))
	result := make([]string, 0, len(fonts)+len(profile.Fonts))
	appendUnique := func(list []string) {
		for _, font := range list {
			if !seen[font] {
				seen[font] = true
				result = append(result, font)
			}
		}
	}
	appendUnique(fonts)
	appendUnique(profile.Fonts)
	appendUnique(windowsEssentialFonts)
	appendUnique(windowsMarkerFonts)
	return filterWindowsHostFonts(result)
}

var (
	windowsHostFontsOnce sync.Once
	windowsHostFontsSet  map[string]bool
)

// installedWindowsFonts 扫描 Windows 宿主机字体目录（支持 TTF/OTF/TTC）与随包 Twemoji Mozilla，返回小写字体族名集合
func installedWindowsFonts() map[string]bool {
	windowsHostFontsOnce.Do(func() {
		if runtime.GOOS != "windows" {
			return
		}
		windir := strings.TrimSpace(os.Getenv("WINDIR"))
		if windir == "" {
			windir = `C:\Windows`
		}
		dirs := []string{filepath.Join(windir, "Fonts")}
		if localAppData := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); localAppData != "" {
			dirs = append(dirs, filepath.Join(localAppData, "Microsoft", "Windows", "Fonts"))
		}
		installed := map[string]bool{"twemoji mozilla": true}
		foundAny := false
		for _, dir := range dirs {
			entries, err := os.ReadDir(dir)
			if err != nil {
				continue
			}
			for _, entry := range entries {
				if entry.IsDir() {
					continue
				}
				switch strings.ToLower(filepath.Ext(entry.Name())) {
				case ".ttf", ".otf", ".ttc":
					if collectFontFileFamilies(filepath.Join(dir, entry.Name()), installed) {
						foundAny = true
					}
				}
			}
		}
		if foundAny {
			windowsHostFontsSet = installed
		}
	})
	return windowsHostFontsSet
}

// filterWindowsHostFonts 在 Windows 宿主机上滤除本机未安装的字体族名，非 Windows 宿主机或无法扫描字体目录时原样返回
func filterWindowsHostFonts(fonts []string) []string {
	installed := installedWindowsFonts()
	if len(installed) == 0 {
		return fonts
	}
	filtered := make([]string, 0, len(fonts))
	for _, font := range fonts {
		if installed[strings.ToLower(font)] {
			filtered = append(filtered, font)
		}
	}
	if len(filtered) == 0 {
		return fonts
	}
	return filtered
}

// collectFontFileFamilies 读取单个 TTF/OTF/TTC 字体文件的 name 表，把全部 Windows 平台字体族名（含本地化名）写入 out
func collectFontFileFamilies(path string, out map[string]bool) bool {
	file, err := os.Open(path)
	if err != nil {
		return false
	}
	defer file.Close()
	header := make([]byte, 12)
	if _, err := io.ReadFull(file, header); err != nil {
		return false
	}
	added := false
	if string(header[:4]) == "ttcf" {
		count := int(binary.BigEndian.Uint32(header[8:12]))
		if count <= 0 || count > 256 {
			return false
		}
		offsets := make([]byte, 4*count)
		if _, err := file.ReadAt(offsets, 12); err != nil {
			return false
		}
		for i := range count {
			off := int64(binary.BigEndian.Uint32(offsets[4*i : 4*i+4]))
			if collectSfntFamilies(file, off, out) {
				added = true
			}
		}
		return added
	}
	return collectSfntFamilies(file, 0, out)
}

// collectSfntFamilies 从 sfnt 表目录偏移处定位并解析 name 表，写入全部 Windows 平台族名（nameID 1/16/21）
func collectSfntFamilies(file *os.File, offset int64, out map[string]bool) bool {
	header := make([]byte, 12)
	if _, err := file.ReadAt(header, offset); err != nil {
		return false
	}
	switch string(header[:4]) {
	case "\x00\x01\x00\x00", "OTTO", "true":
	default:
		return false
	}
	numTables := int(binary.BigEndian.Uint16(header[4:6]))
	if numTables <= 0 || numTables > 256 {
		return false
	}
	directory := make([]byte, 16*numTables)
	if _, err := file.ReadAt(directory, offset+12); err != nil {
		return false
	}
	for i := 0; i < len(directory); i += 16 {
		if string(directory[i:i+4]) != "name" {
			continue
		}
		tableOff := int64(binary.BigEndian.Uint32(directory[i+8 : i+12]))
		tableLen := int(binary.BigEndian.Uint32(directory[i+12 : i+16]))
		if tableLen < 6 || tableLen > 4*1024*1024 {
			return false
		}
		table := make([]byte, tableLen)
		if _, err := file.ReadAt(table, tableOff); err != nil {
			return false
		}
		count := int(binary.BigEndian.Uint16(table[2:4]))
		storageOff := int(binary.BigEndian.Uint16(table[4:6]))
		if storageOff > len(table) {
			return false
		}
		added := false
		for r := range count {
			recOff := 6 + 12*r
			if recOff+12 > len(table) {
				break
			}
			platform := binary.BigEndian.Uint16(table[recOff : recOff+2])
			encoding := binary.BigEndian.Uint16(table[recOff+2 : recOff+4])
			nameID := binary.BigEndian.Uint16(table[recOff+6 : recOff+8])
			length := int(binary.BigEndian.Uint16(table[recOff+8 : recOff+10]))
			strOff := int(binary.BigEndian.Uint16(table[recOff+10 : recOff+12]))
			if platform != 3 || (encoding != 0 && encoding != 1 && encoding != 10) || (nameID != 1 && nameID != 16 && nameID != 21) {
				continue
			}
			start := storageOff + strOff
			if start+length > len(table) || length < 2 {
				continue
			}
			units := make([]uint16, length/2)
			for u := range units {
				units[u] = binary.BigEndian.Uint16(table[start+2*u : start+2*u+2])
			}
			if name := strings.TrimSpace(string(utf16.Decode(units))); name != "" {
				out[strings.ToLower(name)] = true
				added = true
			}
		}
		return added
	}
	return false
}

func fontList(value any) []string {
	var fonts []string
	switch items := value.(type) {
	case []string:
		fonts = items
	case []any:
		for _, item := range items {
			font, _ := item.(string)
			fonts = append(fonts, font)
		}
	}
	return fonts
}

func isOptionalWindowsFont(profile windowsProfileData, font string) bool {
	for _, pack := range profile.OptionalFontPacks {
		if slices.Contains(pack.Fonts, font) {
			return true
		}
	}
	return false
}

// windowsFonts 校验字体列表是否全部属于基础清单、可选字体包、区域补充字体或已保存的 Windows 本地化字体名
func windowsFonts(value any, locale string) bool {
	fonts := fontList(value)
	if len(fonts) == 0 {
		return false
	}
	profile := windowsProfile()
	for _, font := range fonts {
		if !slices.Contains(profile.Fonts, font) && !slices.Contains(localeFonts(locale), font) && !slices.Contains(profile.LegacyLocalizedFonts, font) && !isOptionalWindowsFont(profile, font) {
			return false
		}
	}
	return true
}
