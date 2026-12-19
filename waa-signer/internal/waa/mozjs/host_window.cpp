// host_window.cpp 实现惰性全局、标准类解析、非活跃 Realm 标记与 Realm 起点时钟等宿主原生函数
#include "mozjs_internal.h"

#include <utility>
#include <vector>

#include "js/GlobalObject.h"

// HostLazyGlobals 挂起目标全局对象的惰性属性并安装 Window 钩子
// 参数：(resolveCb, enumCb, deleteNames, lazyNames[, targetGlobal])，省略 targetGlobal 时取当前全局对象
bool HostLazyGlobals(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* rawTarget = (args.length() >= 5 && args[4].isObject()) ? js::CheckedUnwrapStatic(&args[4].toObject())
                                                                   : JS::CurrentGlobalOrNull(cx);
  if (!rawTarget) {
    return false;
  }
  JS::RootedObject global(cx, rawTarget);
  // 在调用方 Realm 读取待删除键名与布隆过滤器列表，再切入目标 Realm 应用（支持跨 compartment/Zone）
  std::vector<std::string> delNames;
  {
    JS::RootedObject names(cx, &args[2].toObject());
    uint32_t count = 0;
    if (!JS::GetArrayLength(cx, names, &count)) {
      return false;
    }
    delNames.reserve(count);
    JS::RootedValue name(cx);
    for (uint32_t index = 0; index < count; index++) {
      if (!JS_GetElement(cx, names, index, &name)) {
        return false;
      }
      if (name.isString()) {
        JSLinearString* lin = JS_EnsureLinearString(cx, name.toString());
        if (!lin) {
          return false;
        }
        std::string utf8;
        size_t len = JS::GetDeflatedUTF8StringLength(lin);
        utf8.resize(len);
        if (len > 0) {
          JS::DeflateStringToUTF8Buffer(lin, mozilla::Span(utf8.data(), len));
        }
        delNames.push_back(std::move(utf8));
      }
    }
  }
  LazyKeyFilter* newFilter = nullptr;
  if (args.length() >= 4 && args[3].isObject()) {
    JS::RootedObject lazyNames(cx, &args[3].toObject());
    uint32_t lazyCount = 0;
    if (!JS::GetArrayLength(cx, lazyNames, &lazyCount)) {
      return false;
    }
    newFilter = new LazyKeyFilter();
    JS::RootedValue item(cx);
    for (uint32_t index = 0; index < lazyCount; index++) {
      if (!JS_GetElement(cx, lazyNames, index, &item)) {
        delete newFilter;
        return false;
      }
      if (item.isString()) {
        JSLinearString* linear = JS_EnsureLinearString(cx, item.toString());
        if (!linear) {
          delete newFilter;
          return false;
        }
        newFilter->add(HashLinearString(linear));
      }
    }
  }
  {
    JSAutoRealm ar(cx, global);
    JS::RootedId id(cx);
    for (const std::string& utf8 : delNames) {
      JSString* str = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(utf8.data(), utf8.size()));
      if (!str || !JS_StringToId(cx, JS::RootedString(cx, str), &id) ||
          !mozjs_delete_global_property(cx, global, id)) {
        delete newFilter;
        return false;
      }
    }
    JS::RootedValue resolveCb(cx, args[0]);
    JS::RootedValue enumCb(cx, args[1]);
    if (!JS_WrapValue(cx, &resolveCb) || !JS_WrapValue(cx, &enumCb)) {
      delete newFilter;
      return false;
    }
    JS::SetReservedSlot(global, JSCLASS_GLOBAL_SLOT_COUNT, resolveCb);
    JS::SetReservedSlot(global, JSCLASS_GLOBAL_SLOT_COUNT + 1, enumCb);
    JS::Value oldFilter = JS::GetReservedSlot(global, JSCLASS_GLOBAL_SLOT_COUNT + 2);
    if (!oldFilter.isUndefined()) {
      delete static_cast<LazyKeyFilter*>(oldFilter.toPrivate());
      JS::SetReservedSlot(global, JSCLASS_GLOBAL_SLOT_COUNT + 2, JS::UndefinedValue());
    }
    if (newFilter) {
      JS::SetReservedSlot(global, JSCLASS_GLOBAL_SLOT_COUNT + 2, JS::PrivateValue(newFilter));
    }
  }
  args.rval().setUndefined();
  return true;
}

// HostHasOwn 检查 targetGlobal 上是否已存在自有属性 id，不触发 WindowResolve 或标准类物化
bool HostHasOwn(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (args.length() < 2 || !args[0].isObject()) {
    args.rval().setBoolean(false);
    return true;
  }
  JSObject* unwrapped = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrapped) {
    args.rval().setBoolean(false);
    return true;
  }
  JS::RootedObject targetGlobal(cx, unwrapped);
  JS::RootedValue keyVal(cx, args[1]);
  bool found = false;
  {
    JSAutoRealm ar(cx, targetGlobal);
    if (!JS_WrapValue(cx, &keyVal)) {
      return false;
    }
    JS::RootedId id(cx);
    if (!JS_ValueToId(cx, keyVal, &id)) {
      return false;
    }
    if (!JS_AlreadyHasOwnPropertyById(cx, targetGlobal, id, &found)) {
      return false;
    }
  }
  args.rval().setBoolean(found);
  return true;
}

// HostResolveStandard 在 targetGlobal 上按需物化单个标准类，期间置位 resolving 防止重入 WindowResolve
bool HostResolveStandard(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (args.length() < 2 || !args[0].isObject()) {
    args.rval().setBoolean(false);
    return true;
  }
  JSObject* unwrapped = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrapped) {
    args.rval().setBoolean(false);
    return true;
  }
  JS::RootedObject targetGlobal(cx, unwrapped);
  JS::RootedValue keyVal(cx, args[1]);
  bool resolved = false;
  {
    JSAutoRealm ar(cx, targetGlobal);
    if (!JS_WrapValue(cx, &keyVal)) {
      return false;
    }
    JS::RootedId id(cx);
    if (!JS_ValueToId(cx, keyVal, &id)) {
      return false;
    }
    auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
    bool prev = mz->resolving;
    mz->resolving = true;
    bool ok = JS_ResolveStandardClass(cx, targetGlobal, id, &resolved);
    mz->resolving = prev;
    if (!ok) {
      return false;
    }
  }
  args.rval().setBoolean(resolved);
  return true;
}

// HostStdClassNames 返回 SpiderMonkey 全部标准类名称列表（含已解析类），不触发任何标准类物化
bool HostStdClassNames(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JSObject* unwrapped = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrapped) {
    return false;
  }
  JS::RootedObject targetGlobal(cx, unwrapped);
  std::vector<std::string> names;
  {
    JSAutoRealm ar(cx, targetGlobal);
    JS::RootedIdVector ids(cx);
    if (!JS_NewEnumerateStandardClassesIncludingResolved(cx, targetGlobal, &ids, false)) {
      return false;
    }
    names.reserve(ids.length());
    for (size_t i = 0; i < ids.length(); i++) {
      if (ids[i].isString()) {
        JSLinearString* lin = ids[i].toLinearString();
        size_t len = JS::GetDeflatedUTF8StringLength(lin);
        std::string s(len, '\0');
        if (len > 0) {
          JS::DeflateStringToUTF8Buffer(lin, mozilla::Span(s.data(), len));
        }
        names.push_back(std::move(s));
      }
    }
  }
  JS::RootedObject arr(cx, JS::NewArrayObject(cx, names.size()));
  if (!arr) {
    return false;
  }
  JS::RootedValue val(cx);
  for (size_t i = 0; i < names.size(); i++) {
    JSString* s = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(names[i].data(), names[i].size()));
    if (!s) {
      return false;
    }
    val.setString(s);
    if (!JS_DefineElement(cx, arr, uint32_t(i), val, JSPROP_ENUMERATE)) {
      return false;
    }
  }
  args.rval().setObject(*arr);
  return true;
}

// HostArrayProtoValues 在 targetGlobal 所属 Realm 读取 Array.prototype.values 并包装返回
bool HostArrayProtoValues(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (args.length() < 1 || !args[0].isObject()) {
    args.rval().setUndefined();
    return true;
  }
  JSObject* unwrapped = js::CheckedUnwrapStatic(&args[0].toObject());
  if (!unwrapped) {
    args.rval().setUndefined();
    return true;
  }
  JS::RootedObject targetGlobal(cx, unwrapped);
  JS::RootedValue val(cx);
  {
    JSAutoRealm ar(cx, targetGlobal);
    JS::RootedObject arrProto(cx, JS::GetRealmArrayPrototype(cx));
    if (!arrProto || !JS_GetProperty(cx, arrProto, "values", &val)) {
      return false;
    }
  }
  if (!JS_WrapValue(cx, &val)) {
    return false;
  }
  args.rval().set(val);
  return true;
}

// HostSetNonLive 标记已从 DOM 移除的 iframe 全局对象所属 Realm 为非活跃并仅清理缓存槽，保留惰性全局解析与枚举随窗口由 GC 回收
bool HostSetNonLive(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (args.length() >= 1 && args[0].isObject()) {
    JSObject* obj = js::CheckedUnwrapStatic(&args[0].toObject());
    if (obj && JS::GetClass(obj) == &WindowClass) {
      ClearWindowCacheSlots(obj);
      if (JS::Realm* realm = JS::GetObjectRealmOrNull(obj)) {
        JS::SetRealmNonLive(realm);
      }
    }
  }
  args.rval().setUndefined();
  return true;
}

// HostSetRealmClock 在目标 Window 槽 +5 记录该 Realm 的起点 VM 时钟，供 Performance.now 零跨 Realm 快路径使用
bool HostSetRealmClock(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (args.length() >= 2 && args[0].isObject() && args[1].isNumber()) {
    JSObject* obj = js::CheckedUnwrapStatic(&args[0].toObject());
    if (obj && JS::GetClass(obj) == &WindowClass) {
      JS::SetReservedSlot(obj, JSCLASS_GLOBAL_SLOT_COUNT + 5, JS::DoubleValue(args[1].toNumber()));
    }
  }
  args.rval().setUndefined();
  return true;
}
