package waa

import (
	cryptorand "crypto/rand"
	_ "embed"
	"encoding/json"
	"math"

	"github.com/Mag1cFall/AIStudio2API/internal/waa/mozjs"
)

// closurePlaceholder 是分片共享形状表中的占位名，各账户顶层 Realm 按各自随机名替换
const closurePlaceholder = "closure_lm_0"

// shardShapeInitScript 在分片锚点 Realm 中解析一次只读形状表并挂载按需懒加载的 defaults/members/iface
//
//go:embed shard_shape_init.js
var shardShapeInitScript string

// statelessHostNatives 返回与账户状态无关、在分片内所有 VM 共用的 10 个 Go 原生函数
func statelessHostNatives() map[string]hostNative {
	return map[string]hostNative{
		"decodeDataImage": {1, func(call *mozjs.Call) error {
			data, err := json.Marshal(decodeDataImage(call.ArgString(0)))
			if err != nil {
				return err
			}
			call.Return(mozjs.String(string(data)))
			return nil
		}},
		"decodeBlobImage": {2, func(call *mozjs.Call) error {
			raw, ok := call.ArgBytes(0)
			if !ok {
				return &mozjs.ThrowError{Type: "TypeError", Message: "decodeBlobImage expects binary data"}
			}
			data, err := json.Marshal(decodeBlobImage(raw, call.ArgString(1)))
			if err != nil {
				return err
			}
			call.Return(mozjs.String(string(data)))
			return nil
		}},
		"digest": {2, func(call *mozjs.Call) error {
			data, ok := call.ArgBytes(1)
			if !ok {
				return &mozjs.ThrowError{Type: "TypeError", Message: "digest expects binary data"}
			}
			call.ReturnBytes(digestBytes(call.ArgString(0), data))
			return nil
		}},
		"encodingName": {1, func(call *mozjs.Call) error {
			call.Return(mozjs.String(encodingName(call.ArgString(0))))
			return nil
		}},
		"decodeText": {3, func(call *mozjs.Call) error {
			data, ok := call.ArgBytes(1)
			if !ok {
				return &mozjs.ThrowError{Type: "TypeError", Message: "decodeText expects binary data"}
			}
			fatalArg := call.Arg(2)
			call.ReleaseValue(fatalArg)
			text, err := decodeText(call.ArgString(0), data, fatalArg.Bool)
			if err != nil {
				// 返回 null 由调用方在目标 Realm 构造对应 TypeError，避免跨 Realm 错误原型不一致
				call.Return(mozjs.Null())
				return nil
			}
			call.Return(mozjs.String(text))
			return nil
		}},
		"parseURL": {2, func(call *mozjs.Call) error {
			var base *string
			value := call.Arg(1)
			defer call.ReleaseValue(value)
			if value.Kind == mozjs.KindString {
				base = &value.String
			}
			call.Return(urlJSON(parseURL(call.ArgString(0), base)))
			return nil
		}},
		"updateURL": {3, func(call *mozjs.Call) error {
			call.Return(urlJSON(updateURL(call.ArgString(0), call.ArgString(1), call.ArgString(2))))
			return nil
		}},
		"randomUUID": {0, func(call *mozjs.Call) error {
			call.Return(mozjs.String(randomUUID()))
			return nil
		}},
		"randomBytes": {1, func(call *mozjs.Call) error {
			const maxRandomBytesLen = 1 << 20
			rawLen := call.ArgNumber(0)
			if math.IsNaN(rawLen) || rawLen <= 0 {
				call.ReturnBytes(nil)
				return nil
			}
			if math.IsInf(rawLen, 1) || rawLen > maxRandomBytesLen {
				return &mozjs.ThrowError{Type: "RangeError", Message: "randomBytes length exceeds limit"}
			}
			data := make([]byte, int(rawLen))
			if _, err := cryptorand.Read(data); err != nil {
				return err
			}
			call.ReturnBytes(data)
			return nil
		}},
		"shapeEntry": {2, func(call *mozjs.Call) error {
			shape, err := firefoxShape()
			if err != nil {
				return err
			}
			var entries map[string]string
			switch call.ArgString(0) {
			case "pr":
				entries = shape.members
			case "iface":
				entries = shape.ifaces
			default:
				entries = shape.defaults
			}
			call.Return(mozjs.String(entries[call.ArgString(1)]))
			return nil
		}},
	}
}
