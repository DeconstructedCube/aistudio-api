// context_roots.cpp 实现 WindowClass、根表槽位管理、跨边界值转换与全局惰性解析/枚举钩子
#include "mozjs_internal.h"

#include <cstdlib>
#include <cstring>

#include "js/GlobalObject.h"
#include "js/RealmOptions.h"

// HashLinearString 计算线性 JSString 的 FNV-1a 哈希，不分配内存
uint64_t HashLinearString(JSLinearString* linear) {
  JS::AutoCheckCannotGC nogc;
  size_t len = JS::GetLinearStringLength(linear);
  if (JS::LinearStringHasLatin1Chars(linear)) {
    const JS::Latin1Char* chars = JS::GetLatin1LinearStringChars(nogc, linear);
    return LazyKeyFilter::hashChars(chars, len);
  }
  const char16_t* chars = JS::GetTwoByteLinearStringChars(nogc, linear);
  return LazyKeyFilter::hashChars16(chars, len);
}

// WindowClassOps 按形状表惰性解析与枚举全局名称
static const JSClassOps WindowClassOps = {
    .newEnumerate = WindowEnumerate,
    .resolve = WindowResolve,
    .finalize = WindowFinalize,
    .trace = JS_GlobalObjectTraceHook,
};

// WindowClass 在 JSCLASS_GLOBAL_SLOT_COUNT 之后保留 7 个宿主槽：
// - +0：惰性解析回调；+1：枚举回调；+2：堆分配的 LazyKeyFilter*（所有权归 Window 对象）
// - +3：本 Realm 缓存的 performance 单例；+4：本 Realm 缓存的 document 单例；+5：Realm 起点 VM 时钟（ms）
// - +6：快路径状态位掩码（WindowFastFlags，Int32Value）
// JSCLASS_FOREGROUND_FINALIZE 确保槽 +2 在主线程析构
const JSClass WindowClass = {"Window", JSCLASS_GLOBAL_FLAGS_WITH_SLOTS(7) | JSCLASS_FOREGROUND_FINALIZE, &WindowClassOps};

// ClearWindowCacheSlots 仅清空 Window 单例、起点时钟与快路径状态缓存槽，保留惰性解析回调与名称过滤器随窗口对象由 GC 回收
void ClearWindowCacheSlots(JSObject* object) {
  JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 3, JS::UndefinedValue());
  JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 4, JS::UndefinedValue());
  JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 5, JS::UndefinedValue());
  JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 6, JS::UndefinedValue());
}

// ClearWindowSlots 清空 Window 全部宿主槽并提前释放槽 +2 的 LazyKeyFilter，用于整 VM 关闭时立即断开引用
void ClearWindowSlots(JSObject* object) {
  JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT, JS::UndefinedValue());
  JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 1, JS::UndefinedValue());
  JS::Value slot = JS::GetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 2);
  if (!slot.isUndefined()) {
    delete static_cast<LazyKeyFilter*>(slot.toPrivate());
    JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 2, JS::UndefinedValue());
  }
  ClearWindowCacheSlots(object);
}

void WindowFinalize(JS::GCContext* gcx, JSObject* object) {
  JS::Value slot = JS::GetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 2);
  if (!slot.isUndefined()) {
    delete static_cast<LazyKeyFilter*>(slot.toPrivate());
    JS::SetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 2, JS::UndefinedValue());
  }
}

// Keep 将值写入根表并返回 1 起始句柄，优先复用 freeSlots
uint32_t Keep(mz_context* mz, const JS::Value& value) {
  if (!mz->freeSlots.empty()) {
    uint32_t index = mz->freeSlots.back();
    mz->freeSlots.pop_back();
    mz->slots[index] = value;
    mz->slotAlive[index] = 1;
    return index + 1;
  }
  mz->slots.emplace_back(value);
  mz->slotAlive.push_back(1);
  return uint32_t(mz->slots.size());
}

// Slot 返回句柄对应的值，0 或已释放句柄为 undefined
JS::Value Slot(mz_context* mz, uint32_t handle) {
  if (handle == 0 || handle > mz->slots.size() || !mz->slotAlive[handle - 1]) {
    return JS::UndefinedValue();
  }
  return mz->slots[handle - 1].get();
}

// TraceRoots 追踪根表与拒绝记录中的值
void TraceRoots(JSTracer* trc, void* data) {
  auto* mz = static_cast<mz_context*>(data);
  for (auto& slot : mz->slots) {
    JS::TraceEdge(trc, &slot, "mozjs slot");
  }
  for (auto& rejection : mz->rejections) {
    JS::TraceEdge(trc, &rejection.promise, "mozjs rejection");
  }
}

char* CopyString(const char* data, size_t len) {
  char* copy = static_cast<char*>(malloc(len + 1));
  if (!copy) {
    return nullptr;
  }
  if (len) {
    memcpy(copy, data, len);
  }
  copy[len] = 0;
  return copy;
}

bool EncodeUTF8(JSContext* cx, JS::HandleString str, std::string* out) {
  JS::UniqueChars chars = JS_EncodeStringToUTF8(cx, str);
  if (!chars) {
    return false;
  }
  out->assign(chars.get());
  return true;
}

// ToJS 将跨边界值转为当前 Realm 的 JS 值，句柄值自动执行跨 compartment 包装
bool ToJS(mz_context* mz, JSContext* cx, const mz_value& value, JS::MutableHandleValue out) {
  switch (value.kind) {
    case MZ_NULL:
      out.setNull();
      return true;
    case MZ_BOOL:
      out.setBoolean(value.boolean);
      return true;
    case MZ_NUMBER:
      out.setNumber(value.number);
      return true;
    case MZ_STRING: {
      JSString* str = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(value.str, value.len));
      if (!str) {
        return false;
      }
      out.setString(str);
      return true;
    }
    case MZ_HANDLE:
      out.set(Slot(mz, value.handle));
      return JS_WrapValue(cx, out);
    default:
      out.setUndefined();
      return true;
  }
}

// FromJS 将 JS 值转为跨边界值
// 字符串以 malloc 复制为 UTF-8（须经 mz_free 释放），非原始值写入根表（须经 mz_release 释放）
bool FromJS(mz_context* mz, JSContext* cx, JS::HandleValue value, mz_value* out) {
  memset(out, 0, sizeof(*out));
  if (value.isUndefined()) {
    out->kind = MZ_UNDEFINED;
  } else if (value.isNull()) {
    out->kind = MZ_NULL;
  } else if (value.isBoolean()) {
    out->kind = MZ_BOOL;
    out->boolean = value.toBoolean();
  } else if (value.isNumber()) {
    out->kind = MZ_NUMBER;
    out->number = value.toNumber();
  } else if (value.isString()) {
    JSLinearString* linear = JS_EnsureLinearString(cx, value.toString());
    if (!linear) {
      return false;
    }
    out->kind = MZ_STRING;
    out->len = JS::GetDeflatedUTF8StringLength(linear);
    out->str = static_cast<char*>(malloc(out->len + 1));
    if (!out->str) {
      out->kind = MZ_UNDEFINED;
      out->len = 0;
      return false;
    }
    JS::DeflateStringToUTF8Buffer(linear, mozilla::Span(out->str, out->len));
    out->str[out->len] = 0;
  } else {
    out->kind = MZ_HANDLE;
    out->handle = Keep(mz, value);
  }
  return true;
}

void SetCapturedError(mz_context* mz, const char* message) {
  if (mz->exception.value) {
    mz_release(mz, mz->exception.value);
  }
  mz->exception = CapturedException();
  mz->exception.present = true;
  mz->exception.message = message;
}

// WindowResolve 将首次访问的全局名称交给所属 Realm 的宿主解析，未挂钩子时回退标准类解析
// 经 mz->resolving 防止重入，并先以槽 +2 的布隆过滤器排除未登记名称
bool WindowResolve(JSContext* cx, JS::HandleObject object, JS::HandleId id, bool* resolved) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  *resolved = false;
  if (mz->resolving) {
    return true;
  }
  JS::RootedValue callback(cx, JS::GetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT));
  if (callback.isUndefined()) {
    mz->resolving = true;
    bool ok = JS_ResolveStandardClass(cx, object, id, resolved);
    mz->resolving = false;
    return ok;
  }
  if (!id.isString()) {
    return true;
  }
  JS::Value filterSlot = JS::GetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 2);
  if (!filterSlot.isUndefined()) {
    auto* filter = static_cast<LazyKeyFilter*>(filterSlot.toPrivate());
    if (filter && !filter->mightContain(HashLinearString(id.toLinearString()))) {
      return true;
    }
  }
  JS::RootedValue argument(cx);
  if (!JS_IdToValue(cx, id, &argument)) {
    return false;
  }
  mz->resolving = true;
  JS::RootedValue result(cx);
  bool ok = JS::Call(cx, JS::UndefinedHandleValue, callback, JS::HandleValueArray(argument), &result);
  mz->resolving = false;
  *resolved = ok && result.toBoolean();
  return ok;
}

// WindowEnumerate 按宿主枚举回调列出尚未解析的名称，再由引擎追加已定义属性
bool WindowEnumerate(JSContext* cx, JS::HandleObject object, JS::MutableHandleIdVector properties, bool enumerableOnly) {
  JS::RootedValue callback(cx, JS::GetReservedSlot(object, JSCLASS_GLOBAL_SLOT_COUNT + 1));
  if (callback.isUndefined()) {
    return JS_NewEnumerateStandardClasses(cx, object, properties, enumerableOnly);
  }
  JS::RootedValue argument(cx, JS::BooleanValue(enumerableOnly));
  JS::RootedValue result(cx);
  if (!JS::Call(cx, JS::UndefinedHandleValue, callback, JS::HandleValueArray(argument), &result)) {
    return false;
  }
  JS::RootedObject names(cx, &result.toObject());
  uint32_t count;
  if (!JS::GetArrayLength(cx, names, &count)) {
    return false;
  }
  JS::RootedValue name(cx);
  JS::RootedId id(cx);
  for (uint32_t index = 0; index < count; index++) {
    if (!JS_GetElement(cx, names, index, &name) || !JS_ValueToId(cx, name, &id) || !properties.append(id)) {
      return false;
    }
  }
  return true;
}
