package waa

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"io"
	"regexp"
	"strings"
	"sync"
)

func gunzip(data []byte) ([]byte, error) {
	reader, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	return io.ReadAll(reader)
}

func firefoxShapeJSON() (string, error) {
	data, err := gunzip(firefoxShapeGzip)
	return string(data), err
}

// shapeTable 是进程内准备一次、各 VM 共用的只读形状表，各 VM 仅在首次读取某接口时按需解析
type shapeTable struct {
	// parts 将 defaults/builtins 置空、interfaces 压缩为索引后按 Closure 监听表全局名切分，供各 VM 拼入随机名
	parts []string
	// names 是 defaults 的接口名按原顺序编码的 JSON 数组
	names string
	// defaults、members、ifaces 分别按接口名保存实例默认值、原型成员与接口元信息的 JSON
	defaults map[string]string
	members  map[string]string
	ifaces   map[string]string
}

var firefoxShape = sync.OnceValues(func() (*shapeTable, error) {
	shape, err := firefoxShapeJSON()
	if err != nil {
		return nil, err
	}
	table := &shapeTable{defaults: map[string]string{}, members: map[string]string{}, ifaces: map[string]string{}}
	var text strings.Builder
	last := 0
	decoder := json.NewDecoder(strings.NewReader(shape))
	if _, err := decoder.Token(); err != nil {
		return nil, err
	}
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil {
			return nil, err
		}
		var value json.RawMessage
		if err := decoder.Decode(&value); err != nil {
			return nil, err
		}
		var replaced string
		switch key {
		case "defaults":
			replaced, err = "{}", table.splitDefaults(value)
		case "interfaces":
			replaced, err = table.splitInterfaces(value)
		case "builtins":
			replaced, err = "{}", nil
		default:
			continue
		}
		if err != nil {
			return nil, err
		}
		end := int(decoder.InputOffset())
		text.WriteString(shape[last : end-len(value)])
		text.WriteString(replaced)
		last = end
	}
	text.WriteString(shape[last:])
	table.parts = closureListenerMapPattern.Split(text.String(), -1)
	return table, nil
})

// splitDefaults 把各接口默认值按接口名移入 defaults，并按原顺序记下接口名
func (table *shapeTable) splitDefaults(value json.RawMessage) error {
	entries := json.NewDecoder(bytes.NewReader(value))
	if _, err := entries.Token(); err != nil {
		return err
	}
	var names []string
	for entries.More() {
		name, err := entries.Token()
		if err != nil {
			return err
		}
		var entry json.RawMessage
		if err := entries.Decode(&entry); err != nil {
			return err
		}
		names = append(names, name.(string))
		table.defaults[name.(string)] = string(entry)
	}
	encoded, err := json.Marshal(names)
	table.names = string(encoded)
	return err
}

// splitInterfaces 拆分接口表，将各接口的 pr 移入 members、其余元信息移入 ifaces
// 形状表本身仅保留继承链 parents、别名 aliases 与成对迭代器列表 pi
func (table *shapeTable) splitInterfaces(value json.RawMessage) (string, error) {
	var interfaces []map[string]json.RawMessage
	if err := json.Unmarshal(value, &interfaces); err != nil {
		return "", err
	}
	parents := make(map[string]any, len(interfaces))
	aliases := make(map[string]string)
	var pi []string
	seen := make(map[string]bool, len(interfaces))
	for _, info := range interfaces {
		var name, cn, p, pp string
		if err := json.Unmarshal(info["n"], &name); err != nil {
			return "", err
		}
		_ = json.Unmarshal(info["cn"], &cn)
		_ = json.Unmarshal(info["p"], &p)
		_ = json.Unmarshal(info["pp"], &pp)
		var members []struct {
			N  string `json:"n"`
			Fn string `json:"fn"`
		}
		if err := json.Unmarshal(info["pr"], &members); err != nil {
			return "", err
		}
		for _, member := range members {
			if member.N == "@@iterator" && member.Fn == "entries" {
				pi = append(pi, name)
				break
			}
		}
		table.members[name] = string(info["pr"])
		delete(info, "pr")
		seen[name] = true
		if cn != name {
			aliases[name] = cn
			continue
		}
		var parent any
		if pp != "" && pp != "Object" && seen[pp] {
			parent = pp
		} else if p != "" {
			parent = p
		}
		parents[name] = parent
		encodedInfo, err := json.Marshal(info)
		if err != nil {
			return "", err
		}
		table.ifaces[name] = string(encodedInfo)
	}
	encoded, err := json.Marshal(struct {
		Parents map[string]any    `json:"parents"`
		Aliases map[string]string `json:"aliases"`
		PI      []string          `json:"pi"`
	}{Parents: parents, Aliases: aliases, PI: pi})
	return string(encoded), err
}

// closureListenerMapPattern 匹配 Closure 事件库在页面载入时以随机数命名的监听表全局名
var closureListenerMapPattern = regexp.MustCompile(`closure_lm_\d+`)
