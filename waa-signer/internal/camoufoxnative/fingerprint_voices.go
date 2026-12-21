package camoufoxnative

import (
	_ "embed"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"sync"
)

// windowsVoiceListsJSON 为真实 Windows Firefox 指纹中的语音清单及其出现次数
//
//go:embed windows_voices.json
var windowsVoiceListsJSON []byte

// windowsVoiceList 为一台 Windows 上 Firefox 列出的全部语音（名称:语言:local）与它在真实指纹中的出现次数
type windowsVoiceList struct {
	Weight float64  `json:"weight"`
	Voices []string `json:"voices"`
}

var windowsVoiceLists = sync.OnceValue(func() []windowsVoiceList {
	var lists []windowsVoiceList
	if err := json.Unmarshal(windowsVoiceListsJSON, &lists); err != nil {
		panic(err)
	}
	return lists
})

// voiceLanguages 返回语音清单所属系统的小写语言标签，各语言系统都带的 Zira Desktop 不计，只有它或为空的清单属于英文系统
func voiceLanguages(list windowsVoiceList) []string {
	var languages []string
	for _, entry := range list.Voices {
		parts := strings.Split(entry, ":")
		language := strings.ToLower(parts[len(parts)-2])
		if !strings.HasPrefix(entry, "Microsoft Zira Desktop ") && !slices.Contains(languages, language) {
			languages = append(languages, language)
		}
	}
	if len(languages) == 0 {
		return []string{"en-us"}
	}
	return languages
}

// windowsVoices 按权重抽取匹配账户语言的真实 Windows Firefox 语音清单（isDefault 恒为 false）
// 英语账户仅抽纯英语清单；非英语账户优先匹配仅含本语种（及可选英语）的清单，无匹配时回退纯英语清单
func windowsVoices(locale string) []map[string]any {
	tag := strings.ToLower(locale)
	prefix, _, _ := strings.Cut(tag, "-")
	english := func(language string) bool { return strings.HasPrefix(language, "en-") }
	pureEnglish := func(languages []string) bool {
		return !slices.ContainsFunc(languages, func(language string) bool { return !english(language) })
	}
	cleanForLocale := func(languages []string) bool {
		return !slices.ContainsFunc(languages, func(language string) bool {
			return language != tag && !strings.HasPrefix(language, prefix+"-") && !english(language)
		})
	}
	var matches []func([]string) bool
	if prefix == "en" {
		matches = []func([]string) bool{
			func(languages []string) bool { return pureEnglish(languages) && slices.Contains(languages, tag) },
			pureEnglish,
		}
	} else {
		matches = []func([]string) bool{
			func(languages []string) bool { return slices.Contains(languages, tag) && cleanForLocale(languages) },
			func(languages []string) bool { return slices.Contains(languages, tag) },
			func(languages []string) bool {
				return slices.ContainsFunc(languages, func(language string) bool { return strings.HasPrefix(language, prefix+"-") }) && cleanForLocale(languages)
			},
			func(languages []string) bool {
				return slices.ContainsFunc(languages, func(language string) bool { return strings.HasPrefix(language, prefix+"-") })
			},
			pureEnglish,
		}
	}
	var lists []weighted[windowsVoiceList]
	for _, match := range matches {
		for _, list := range windowsVoiceLists() {
			if match(voiceLanguages(list)) {
				lists = append(lists, weighted[windowsVoiceList]{list, list.Weight})
			}
		}
		if len(lists) > 0 {
			break
		}
	}
	list := draw(lists)
	voices := make([]map[string]any, 0, len(list.Voices))
	for _, entry := range list.Voices {
		last := strings.LastIndex(entry, ":")
		separator := strings.LastIndex(entry[:last], ":")
		name, language := entry[:separator], entry[separator+1:last]
		voices = append(voices, map[string]any{
			"name":           name,
			"lang":           language,
			"voiceUri":       "urn:moz-tts:sapi:" + name + "?" + language,
			"isDefault":      false,
			"isLocalService": entry[last+1:] == "local",
		})
	}
	return voices
}

func hasLocaleVoiceCatalog(locale string) bool {
	tag := strings.ToLower(strings.TrimSpace(locale))
	if tag == "" {
		return false
	}
	prefix, _, _ := strings.Cut(tag, "-")
	for _, list := range windowsVoiceLists() {
		langs := voiceLanguages(list)
		if slices.Contains(langs, tag) || slices.ContainsFunc(langs, func(l string) bool { return strings.HasPrefix(l, prefix+"-") }) {
			return true
		}
	}
	return false
}

// normalizeVoices 在语音为空、超过 25 项或与账户语种失配时重抽，并将所有条目的 isDefault 归一为 false
func normalizeVoices(config map[string]any, locale string) {
	raw, ok := config["voices"]
	if !ok || raw == nil {
		return
	}
	var items []map[string]any
	switch typed := raw.(type) {
	case []map[string]any:
		items = typed
	case []any:
		items = make([]map[string]any, 0, len(typed))
		for _, entry := range typed {
			if m, ok := entry.(map[string]any); ok {
				items = append(items, m)
			}
		}
	default:
		return
	}
	if len(items) == 0 {
		config["voices"] = windowsVoices(normalizeLocale(locale))
		return
	}
	needRedraw := len(items) > 25
	if !needRedraw && hasLocaleVoiceCatalog(locale) {
		tag := strings.ToLower(strings.TrimSpace(locale))
		prefix, _, _ := strings.Cut(tag, "-")
		matched := false
		for _, item := range items {
			lang := strings.ToLower(strings.TrimSpace(fmt.Sprint(item["lang"])))
			if lang == tag || strings.HasPrefix(lang, prefix+"-") {
				matched = true
				break
			}
		}
		if !matched {
			needRedraw = true
		}
	}
	if needRedraw {
		config["voices"] = windowsVoices(normalizeLocale(locale))
		return
	}
	for _, item := range items {
		if def, _ := item["isDefault"].(bool); def {
			item["isDefault"] = false
		}
	}
}
