package mozjs

/*
#include <stdlib.h>
#include "mozjs.h"
*/
import "C"

import (
	"errors"
	"log/slog"
	"unsafe"
)

// fromC 把 mz_value 转为 Value 并释放其字符串
func fromC(value *C.mz_value) Value {
	result := Value{Kind: Kind(value.kind), Bool: bool(value.boolean), Number: float64(value.number), Handle: Handle(value.handle)}
	if result.Kind == KindString {
		result.String = C.GoStringN(value.str, C.int(value.len))
		C.mz_free(unsafe.Pointer(value.str))
	}
	return result
}

// encodeValue 把单个 Value 写入 dst；若为字符串则分配 C 字符串并返回该指针（无分配时返回 nil）
func encodeValue(dst *C.mz_value, value Value) *C.char {
	dst.kind = C.int32_t(value.Kind)
	dst.boolean = C.bool(value.Bool)
	dst.number = C.double(value.Number)
	dst.handle = C.uint32_t(value.Handle)
	if value.Kind == KindString {
		ptr := C.CString(value.String)
		dst.str = ptr
		dst.len = C.size_t(len(value.String))
		return ptr
	}
	dst.str = nil
	dst.len = 0
	return nil
}

// cValues 把参数写入 buf（容量足够时复用栈上数组），返回写入切片与 C 字符串释放函数
func cValues(values []Value, buf []C.mz_value) ([]C.mz_value, func()) {
	if len(values) == 0 {
		return nil, func() {}
	}
	var converted []C.mz_value
	if len(values) <= len(buf) {
		converted = buf[:len(values)]
	} else {
		converted = make([]C.mz_value, len(values))
	}
	var strBuf [8]*C.char
	strings := strBuf[:0]
	for index, value := range values {
		if ptr := encodeValue(&converted[index], value); ptr != nil {
			strings = append(strings, ptr)
		}
	}
	if len(strings) == 0 {
		return converted, func() {}
	}
	return converted, func() {
		for _, pointer := range strings {
			C.free(unsafe.Pointer(pointer))
		}
	}
}

// Call 封装单次 JS 调用 Go 原生函数的上下文，仅在对应 NativeFunc 返回前有效
type Call struct {
	c       *C.mz_call
	context *Context
}

// Arg 返回第 index 个参数，对象等值的句柄由调用方释放
func (call *Call) Arg(index int) Value {
	var out C.mz_value
	if !C.mz_call_arg(call.c, C.uint32_t(index), &out) {
		return Value{}
	}
	return fromC(&out)
}

// ArgString 返回第 index 个参数的字符串，不是字符串时为空串
func (call *Call) ArgString(index int) string {
	value := call.Arg(index)
	call.context.ReleaseValue(value)
	return value.String
}

// ArgNumber 返回第 index 个参数的数值，不是数值时为 0
func (call *Call) ArgNumber(index int) float64 {
	value := call.Arg(index)
	call.context.ReleaseValue(value)
	return value.Number
}

// ArgBytes 复制第 index 个参数（ArrayBuffer 或视图）的字节，非二进制数据时返回 nil, false
func (call *Call) ArgBytes(index int) ([]byte, bool) {
	var data *C.uint8_t
	var size C.size_t
	if !C.mz_call_arg_bytes(call.c, C.uint32_t(index), &data, &size) {
		return nil, false
	}
	defer C.mz_free(unsafe.Pointer(data))
	return C.GoBytes(unsafe.Pointer(data), C.int(size)), true
}

// ReleaseValue 释放由 Arg 返回的句柄值
func (call *Call) ReleaseValue(value Value) {
	call.context.ReleaseValue(value)
}

func (call *Call) Return(value Value) {
	var item C.mz_value
	if ptr := encodeValue(&item, value); ptr != nil {
		defer C.free(unsafe.Pointer(ptr))
	}
	if !C.mz_call_return(call.c, &item) {
		slog.Error("mozjs mz_call_return 失败", "kind", value.Kind)
	}
}

// ReturnBytes 以字节新建 ArrayBuffer 作为返回值
func (call *Call) ReturnBytes(data []byte) {
	var pointer *C.uint8_t
	if len(data) > 0 {
		pointer = (*C.uint8_t)(unsafe.Pointer(&data[0]))
	}
	if !C.mz_call_return_bytes(call.c, pointer, C.size_t(len(data))) {
		slog.Error("mozjs mz_call_return_bytes 失败", "len", len(data))
	}
}

func (call *Call) throw(kind, message string) {
	cKind, cMessage := C.CString(kind), C.CString(message)
	defer C.free(unsafe.Pointer(cKind))
	defer C.free(unsafe.Pointer(cMessage))
	C.mz_call_throw(call.c, cKind, cMessage)
}

//export mzGoWakeAsync
func mzGoWakeAsync(id C.uintptr_t) {
	value, ok := contexts.Load(uintptr(id))
	if !ok {
		return
	}
	context := value.(*Context)
	context.mu.Lock()
	wake := context.onAsyncWake
	context.mu.Unlock()
	if wake != nil {
		wake()
	}
}

//export mzGoNative
func mzGoNative(id C.uintptr_t, native C.int32_t, raw *C.mz_call) C.bool {
	value, ok := contexts.Load(uintptr(id))
	if !ok {
		return false
	}
	context, ok := value.(*Context)
	if !ok || context == nil {
		return false
	}
	call := &Call{c: raw, context: context}
	if native < 0 || int(native) >= len(context.natives) {
		call.throw("Error", "invalid native function slot")
		return false
	}
	fn := context.natives[native]
	if fn == nil {
		return true
	}
	if err := fn(call); err != nil {
		var thrown *ThrowError
		if errors.As(err, &thrown) {
			call.throw(thrown.Type, thrown.Message)
		} else {
			call.throw("Error", err.Error())
		}
		return false
	}
	return true
}
