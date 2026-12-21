// webidl_trampolines.cpp 实现 WebIDL 元信息缓存、跨 Realm 异常收尾与 C++ JSNative 跳板函数
#include "mozjs_internal.h"

#include <cmath>
#include <cstring>
#include <utility>

#include "js/Exception.h"

uint8_t ClassifyFastMember(const std::string& iface, const std::string& name, uint8_t kind, bool isStatic) {
  if (isStatic) {
    return FAST_NONE;
  }
  if (kind == 'a') {
    if (iface == "Window") {
      if (name == "window") {
        return FAST_WINDOW_WINDOW;
      }
      if (name == "self") {
        return FAST_WINDOW_SELF;
      }
      if (name == "performance") {
        return FAST_WINDOW_PERFORMANCE;
      }
      if (name == "document") {
        return FAST_WINDOW_DOCUMENT;
      }
    } else if (iface == "Document" && name == "hidden") {
      return FAST_DOCUMENT_HIDDEN;
    }
  } else if (kind == 'm' && iface == "Performance" && name == "now") {
    return FAST_PERFORMANCE_NOW;
  }
  return FAST_NONE;
}

// gWebIDLMutex 保护以下三个进程级只读元信息表；表项一经写入不再修改或移除，取出指针后可无锁读取
static std::mutex gWebIDLMutex;
static std::unordered_map<std::string, std::unique_ptr<ProtoSpec>> gProtoSpecs;
static std::unordered_map<std::string, std::unique_ptr<MemberSpec>> gStandaloneMembers;
static std::unordered_map<std::string, std::unique_ptr<CtorSpec>> gCtorSpecs;

const ProtoSpec* FindProtoSpec(const std::string& iface) {
  std::lock_guard<std::mutex> lock(gWebIDLMutex);
  auto it = gProtoSpecs.find(iface);
  return it == gProtoSpecs.end() ? nullptr : it->second.get();
}

void RegisterProtoSpecIfAbsent(const std::string& iface, std::unique_ptr<ProtoSpec> spec) {
  std::lock_guard<std::mutex> lock(gWebIDLMutex);
  if (gProtoSpecs.find(iface) == gProtoSpecs.end()) {
    gProtoSpecs.emplace(iface, std::move(spec));
  }
}

const MemberSpec* InternMemberSpec(const std::string& key, MemberSpec&& spec) {
  std::lock_guard<std::mutex> lock(gWebIDLMutex);
  auto it = gStandaloneMembers.find(key);
  if (it != gStandaloneMembers.end()) {
    return it->second.get();
  }
  auto owned = std::make_unique<MemberSpec>(std::move(spec));
  const MemberSpec* ptr = owned.get();
  gStandaloneMembers.emplace(key, std::move(owned));
  return ptr;
}

const CtorSpec* InternCtorSpec(const std::string& name, const std::string& callBeh,
                               const std::string& constructBeh) {
  std::string key = name + "|" + callBeh + "|" + constructBeh;
  std::lock_guard<std::mutex> lock(gWebIDLMutex);
  auto it = gCtorSpecs.find(key);
  if (it != gCtorSpecs.end()) {
    return it->second.get();
  }
  auto owned = std::make_unique<CtorSpec>(CtorSpec{name, callBeh, constructBeh});
  const CtorSpec* ptr = owned.get();
  gCtorSpecs.emplace(key, std::move(owned));
  return ptr;
}

bool LinearToStdString(JSContext* cx, JSLinearString* linear, std::string* out) {
  size_t len = JS::GetDeflatedUTF8StringLength(linear);
  out->resize(len);
  if (len > 0) {
    JS::DeflateStringToUTF8Buffer(linear, mozilla::Span(out->data(), len));
  }
  return true;
}

JSString* AtomString(JSContext* cx, const std::string& s) {
  return JS_AtomizeStringN(cx, s.data(), s.size());
}

static JS::Realm* AnchorRealm(mz_context* mz) {
  if (!mz || !mz->anchorGlobal) {
    return nullptr;
  }
  JS::Value v = Slot(mz, mz->anchorGlobal);
  if (!v.isObject()) {
    return nullptr;
  }
  return JS::GetObjectRealmOrNull(&v.toObject());
}

static bool IsFromAnchorRealm(JS::Realm* anchor, JS::HandleValue v) {
  if (!anchor || !v.isObject()) {
    return false;
  }
  JSObject* raw = js::UncheckedUnwrap(&v.toObject());
  return raw && JS::GetObjectRealmOrNull(raw) == anchor;
}

bool SetAtomArg(JSContext* cx, JS::MutableHandleValue slot, const std::string& text) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  if (mz) {
    auto it = mz->atomCache.find(&text);
    if (it != mz->atomCache.end()) {
      slot.set(Slot(mz, it->second));
      return true;
    }
  }
  JSString* s = AtomString(cx, text);
  if (!s) {
    return false;
  }
  slot.setString(s);
  if (mz) {
    mz->atomCache.emplace(&text, Keep(mz, slot));
  }
  return true;
}

// EmptyArgsArray 在当前（锚点）Realm 复用只读冻结空数组，供无参 WebIDL 跳板共用
static JSObject* EmptyArgsArray(JSContext* cx) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  if (mz && mz->emptyArr != 0) {
    return &Slot(mz, mz->emptyArr).toObject();
  }
  JS::RootedObject arr(cx, JS::NewArrayObject(cx, 0));
  if (!arr || !JS_FreezeObject(cx, arr)) {
    return nullptr;
  }
  if (mz) {
    mz->emptyArr = Keep(mz, JS::ObjectValue(*arr));
  }
  return arr;
}

bool ArgToStdString(JSContext* cx, JS::HandleValue v, std::string* out) {
  if (!v.isString()) {
    return false;
  }
  JSLinearString* lin = JS_EnsureLinearString(cx, v.toString());
  return lin && LinearToStdString(cx, lin, out);
}

// FinalizeTrampoline 完成跨 Realm 跳板的返回与异常收尾：正常返回时将 rval 包装到调用方 Realm
// 异常来自共享锚点 Realm 且调用方非锚点时，按 name/message 在调用方 Realm 重建异常以隔离锚点原型
// 其余异常保留原异常栈（跨 compartment 时包装）
static bool FinalizeTrampoline(JSContext* cx, JS::HandleObject callee, JS::MutableHandleValue rval, bool ok) {
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  JS::Realm* anchor = AnchorRealm(mz);
  JS::Realm* targetRealm = JS::GetObjectRealmOrNull(callee);
  if (ok) {
    return JS_WrapValue(cx, rval);
  }
  if (!JS_IsExceptionPending(cx)) {
    return false;
  }
  JS::ExceptionStack exnStack(cx);
  if (!JS::StealPendingExceptionStack(cx, &exnStack)) {
    return false;
  }
  JS::RootedValue exnVal(cx, exnStack.exception());
  if (anchor && targetRealm != anchor && IsFromAnchorRealm(anchor, exnVal)) {
    JSObject* raw = js::UncheckedUnwrap(&exnVal.toObject());
    std::string errName = "Error";
    std::string errMsg;
    {
      JSAutoRealm arSrc(cx, raw);
      JS::RootedObject rawObj(cx, raw);
      ReadStringProp(cx, rawObj, "name", &errName);
      ReadStringProp(cx, rawObj, "message", &errMsg);
      JS_ClearPendingException(cx);
    }
    if (errName.empty()) {
      errName = "Error";
    }
    const char* ctorType = "Error";
    if (errName == "TypeError" || errName == "RangeError" || errName == "ReferenceError" ||
        errName == "SyntaxError" || errName == "URIError" || errName == "EvalError" ||
        errName == "InternalError") {
      ctorType = errName.c_str();
    }
    ThrowNamed(cx, ctorType, errMsg.c_str(), nullptr);
    if (strcmp(ctorType, errName.c_str()) != 0 && JS_IsExceptionPending(cx)) {
      JS::RootedValue newExn(cx);
      if (JS_GetPendingException(cx, &newExn) && newExn.isObject()) {
        JS_ClearPendingException(cx);
        JS::RootedObject newObj(cx, &newExn.toObject());
        JSString* ns = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(errName.data(), errName.size()));
        if (ns) {
          JS::RootedValue nv(cx, JS::StringValue(ns));
          JS_SetProperty(cx, newObj, "name", nv);
        }
        JS_SetPendingException(cx, newExn);
      }
    }
    return false;
  }
  if (!exnVal.isObject() || JS::GetCompartment(&exnVal.toObject()) == JS::GetCompartment(callee)) {
    JS::SetPendingExceptionStack(cx, exnStack);
  } else {
    if (!JS_WrapValue(cx, &exnVal)) {
      return false;
    }
    JS_SetPendingException(cx, exnVal);
  }
  return false;
}

// WebIDL*Trampoline 系列将 C++ 原生函数调用转交宿主 JS 派发回调（槽 0 为只读 Spec 指针，槽 1 为派发函数）
// 派发前切入回调所在 Realm 并包装参数，返回前经 FinalizeTrampoline 包装返回值与异常
bool WebIDLGetterTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  auto* spec = static_cast<const MemberSpec*>(js::GetFunctionNativeReserved(callee, 0).toPrivate());
  if (spec->fastKind != FAST_NONE) {
    JSObject* curGlobal = JS::CurrentGlobalOrNull(cx);
    if (curGlobal && JS::GetClass(curGlobal) == &WindowClass) {
      int32_t flags = GetWindowFastFlags(curGlobal);
      bool isOwnWindow = args.thisv().isNullOrUndefined() ||
                         (args.thisv().isObject() && &args.thisv().toObject() == curGlobal);
      if (spec->fastKind == FAST_WINDOW_WINDOW && isOwnWindow) {
        if ((flags & (FAST_FLAG_WINDOW_VERIFIED | FAST_FLAG_WINDOW_DIRTY)) == FAST_FLAG_WINDOW_VERIFIED) {
          args.rval().setObject(*curGlobal);
          return true;
        }
      } else if (spec->fastKind == FAST_WINDOW_SELF && isOwnWindow) {
        if ((flags & (FAST_FLAG_SELF_VERIFIED | FAST_FLAG_SELF_DIRTY)) == FAST_FLAG_SELF_VERIFIED) {
          args.rval().setObject(*curGlobal);
          return true;
        }
      } else if (spec->fastKind == FAST_WINDOW_PERFORMANCE && isOwnWindow) {
        if (!(flags & FAST_FLAG_PERF_DIRTY)) {
          JS::Value cached = JS::GetReservedSlot(curGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 3);
          if (cached.isObject()) {
            args.rval().set(cached);
            return true;
          }
        }
      } else if (spec->fastKind == FAST_WINDOW_DOCUMENT && isOwnWindow) {
        if (!(flags & FAST_FLAG_DOC_DIRTY)) {
          JS::Value cached = JS::GetReservedSlot(curGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 4);
          if (cached.isObject()) {
            args.rval().set(cached);
            return true;
          }
        }
      } else if (spec->fastKind == FAST_DOCUMENT_HIDDEN && args.thisv().isObject() &&
                 (flags & FAST_FLAG_DOC_HIDDEN_SET)) {
        JS::Value cachedDoc = JS::GetReservedSlot(curGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 4);
        if (cachedDoc.isObject() && &args.thisv().toObject() == &cachedDoc.toObject()) {
          args.rval().setBoolean((flags & FAST_FLAG_DOC_HIDDEN_TRUE) != 0);
          return true;
        }
      }
    }
  }
  JS::RootedValue fn(cx, js::GetFunctionNativeReserved(callee, 1));
  JSObject* fnRaw = js::CheckedUnwrapStatic(&fn.toObject());
  if (!fnRaw) {
    return false;
  }
  bool ok = false;
  {
    JSAutoRealm ar(cx, fnRaw);
    JS::RootedValue fnVal(cx, JS::ObjectValue(*fnRaw));
    JS::RootedValueArray<5> argv(cx);
    argv[0].set(args.thisv());
    argv[4].setBoolean(spec->isPromise);
    if (JS_WrapValue(cx, argv[0]) && SetAtomArg(cx, argv[1], spec->iface) && SetAtomArg(cx, argv[2], spec->name) &&
        SetAtomArg(cx, argv[3], spec->fnName)) {
      ok = JS::Call(cx, JS::UndefinedHandleValue, fnVal, argv, args.rval());
    }
  }
  if (!FinalizeTrampoline(cx, callee, args.rval(), ok)) {
    return false;
  }
  if (spec->fastKind != FAST_NONE) {
    JSObject* curGlobal = JS::CurrentGlobalOrNull(cx);
    if (curGlobal && JS::GetClass(curGlobal) == &WindowClass) {
      int32_t flags = GetWindowFastFlags(curGlobal);
      bool isOwnWindow = args.thisv().isNullOrUndefined() ||
                         (args.thisv().isObject() && &args.thisv().toObject() == curGlobal);
      if (spec->fastKind == FAST_WINDOW_WINDOW && isOwnWindow && !(flags & FAST_FLAG_WINDOW_DIRTY)) {
        if (args.rval().isObject() && &args.rval().toObject() == curGlobal) {
          SetWindowFastFlag(curGlobal, FAST_FLAG_WINDOW_VERIFIED);
        } else {
          SetWindowFastFlag(curGlobal, FAST_FLAG_WINDOW_DIRTY);
        }
      } else if (spec->fastKind == FAST_WINDOW_SELF && isOwnWindow && !(flags & FAST_FLAG_SELF_DIRTY)) {
        if (args.rval().isObject() && &args.rval().toObject() == curGlobal) {
          SetWindowFastFlag(curGlobal, FAST_FLAG_SELF_VERIFIED);
        } else {
          SetWindowFastFlag(curGlobal, FAST_FLAG_SELF_DIRTY);
        }
      } else if (spec->fastKind == FAST_WINDOW_PERFORMANCE && isOwnWindow && !(flags & FAST_FLAG_PERF_DIRTY)) {
        if (args.rval().isObject() &&
            JS::GetObjectRealmOrNull(&args.rval().toObject()) == JS::GetObjectRealmOrNull(curGlobal)) {
          JS::SetReservedSlot(curGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 3, args.rval());
        } else {
          SetWindowFastFlag(curGlobal, FAST_FLAG_PERF_DIRTY);
        }
      } else if (spec->fastKind == FAST_WINDOW_DOCUMENT && isOwnWindow && !(flags & FAST_FLAG_DOC_DIRTY)) {
        if (args.rval().isObject() &&
            JS::GetObjectRealmOrNull(&args.rval().toObject()) == JS::GetObjectRealmOrNull(curGlobal)) {
          JS::SetReservedSlot(curGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 4, args.rval());
        } else {
          SetWindowFastFlag(curGlobal, FAST_FLAG_DOC_DIRTY);
        }
      } else if (spec->fastKind == FAST_DOCUMENT_HIDDEN && args.thisv().isObject() && args.rval().isBoolean()) {
        JS::Value cachedDoc = JS::GetReservedSlot(curGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 4);
        if (cachedDoc.isObject() && &args.thisv().toObject() == &cachedDoc.toObject()) {
          SetWindowFastFlag(curGlobal,
                            FAST_FLAG_DOC_HIDDEN_SET | (args.rval().toBoolean() ? FAST_FLAG_DOC_HIDDEN_TRUE : 0));
        }
      }
    }
  }
  return true;
}

bool WebIDLSetterTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  auto* spec = static_cast<const MemberSpec*>(js::GetFunctionNativeReserved(callee, 0).toPrivate());
  JS::RootedObject targetWin(cx);
  if (spec->fastKind == FAST_WINDOW_SELF || spec->fastKind == FAST_WINDOW_PERFORMANCE) {
    JSObject* raw = nullptr;
    if (args.thisv().isNullOrUndefined()) {
      raw = JS::CurrentGlobalOrNull(cx);
    } else if (args.thisv().isObject()) {
      raw = js::CheckedUnwrapStatic(&args.thisv().toObject());
    }
    if (raw && JS::GetClass(raw) == &WindowClass) {
      targetWin = raw;
    }
  }
  JS::RootedValue fn(cx, js::GetFunctionNativeReserved(callee, 1));
  JSObject* fnRaw = js::CheckedUnwrapStatic(&fn.toObject());
  if (!fnRaw) {
    return false;
  }
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  bool ok = false;
  {
    ScopedDepth dispatchGuard(mz ? &mz->scriptDispatchDepth : nullptr, true);
    JSAutoRealm ar(cx, fnRaw);
    JS::RootedValue fnVal(cx, JS::ObjectValue(*fnRaw));
    JS::RootedValueArray<5> argv(cx);
    argv[0].set(args.thisv());
    argv[1].set(args.get(0));
    if (JS_WrapValue(cx, argv[0]) && JS_WrapValue(cx, argv[1]) && SetAtomArg(cx, argv[2], spec->iface) &&
        SetAtomArg(cx, argv[3], spec->name) && SetAtomArg(cx, argv[4], spec->setterName)) {
      ok = JS::Call(cx, JS::UndefinedHandleValue, fnVal, argv, args.rval());
    }
  }
  if (!FinalizeTrampoline(cx, callee, args.rval(), ok)) {
    return false;
  }
  if (targetWin) {
    SetWindowFastFlag(targetWin, spec->fastKind == FAST_WINDOW_SELF ? FAST_FLAG_SELF_DIRTY : FAST_FLAG_PERF_DIRTY);
  }
  return true;
}

bool WebIDLMethodTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  auto* spec = static_cast<const MemberSpec*>(js::GetFunctionNativeReserved(callee, 0).toPrivate());
  if (spec->fastKind == FAST_PERFORMANCE_NOW && args.thisv().isObject()) {
    JSObject* recvRaw = js::CheckedUnwrapStatic(&args.thisv().toObject());
    JSObject* recvGlobal = recvRaw ? JS::GetNonCCWObjectGlobal(recvRaw) : nullptr;
    if (recvGlobal && JS::GetClass(recvGlobal) == &WindowClass &&
        (GetWindowFastFlags(recvGlobal) & FAST_FLAG_PERF_VERIFIED)) {
      JS::Value cachedPerf = JS::GetReservedSlot(recvGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 3);
      JS::Value startedVal = JS::GetReservedSlot(recvGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 5);
      if (cachedPerf.isObject() && recvRaw == &cachedPerf.toObject() && startedVal.isNumber()) {
        args.rval().setNumber(std::floor(mz_clock() - startedVal.toNumber()));
        return true;
      }
    }
  }
  JS::RootedValue fn(cx, js::GetFunctionNativeReserved(callee, 1));
  JSObject* fnRaw = js::CheckedUnwrapStatic(&fn.toObject());
  if (!fnRaw) {
    return false;
  }
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  bool ok = false;
  {
    ScopedDepth dispatchGuard(mz ? &mz->scriptDispatchDepth : nullptr, true);
    JSAutoRealm ar(cx, fnRaw);
    JS::RootedValue fnVal(cx, JS::ObjectValue(*fnRaw));
    JS::RootedObject argArr(cx);
    if (argc == 0) {
      argArr = EmptyArgsArray(cx);
    } else {
      JS::RootedValueVector wrappedArgs(cx);
      bool argsOk = wrappedArgs.reserve(argc);
      for (unsigned i = 0; argsOk && i < argc; i++) {
        JS::RootedValue item(cx, args[i]);
        if (!JS_WrapValue(cx, &item) || !wrappedArgs.append(item)) {
          argsOk = false;
        }
      }
      if (argsOk) {
        argArr = JS::NewArrayObject(cx, wrappedArgs);
      }
    }
    JS::RootedValueArray<7> argv(cx);
    argv[0].set(args.thisv());
    if (argArr) {
      argv[3].setBoolean(spec->isPromise);
      argv[4].setInt32(spec->requiredArity);
      argv[5].setBoolean(spec->isOverloaded);
      argv[6].setObject(*argArr);
      if (JS_WrapValue(cx, argv[0]) && SetAtomArg(cx, argv[1], spec->iface) && SetAtomArg(cx, argv[2], spec->name)) {
        ok = JS::Call(cx, JS::UndefinedHandleValue, fnVal, argv, args.rval());
      }
    }
  }
  if (!FinalizeTrampoline(cx, callee, args.rval(), ok)) {
    return false;
  }
  if (spec->fastKind == FAST_PERFORMANCE_NOW && args.thisv().isObject()) {
    JSObject* recvRaw = js::CheckedUnwrapStatic(&args.thisv().toObject());
    JSObject* recvGlobal = recvRaw ? JS::GetNonCCWObjectGlobal(recvRaw) : nullptr;
    if (recvGlobal && JS::GetClass(recvGlobal) == &WindowClass) {
      JS::Value cachedPerf = JS::GetReservedSlot(recvGlobal, JSCLASS_GLOBAL_SLOT_COUNT + 3);
      if (cachedPerf.isObject() && recvRaw == &cachedPerf.toObject()) {
        SetWindowFastFlag(recvGlobal, FAST_FLAG_PERF_VERIFIED);
      }
    }
  }
  return true;
}

bool WebIDLStaticGetterTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  auto* spec = static_cast<const MemberSpec*>(js::GetFunctionNativeReserved(callee, 0).toPrivate());
  JS::RootedValue fn(cx, js::GetFunctionNativeReserved(callee, 1));
  JSObject* fnRaw = js::CheckedUnwrapStatic(&fn.toObject());
  if (!fnRaw) {
    return false;
  }
  bool ok = false;
  {
    JSAutoRealm ar(cx, fnRaw);
    JS::RootedValue fnVal(cx, JS::ObjectValue(*fnRaw));
    JS::RootedValueArray<2> argv(cx);
    if (SetAtomArg(cx, argv[0], spec->iface) && SetAtomArg(cx, argv[1], spec->name)) {
      ok = JS::Call(cx, JS::UndefinedHandleValue, fnVal, argv, args.rval());
    }
  }
  return FinalizeTrampoline(cx, callee, args.rval(), ok);
}

bool WebIDLStaticMethodTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  auto* spec = static_cast<const MemberSpec*>(js::GetFunctionNativeReserved(callee, 0).toPrivate());
  JS::RootedValue fn(cx, js::GetFunctionNativeReserved(callee, 1));
  JSObject* fnRaw = js::CheckedUnwrapStatic(&fn.toObject());
  if (!fnRaw) {
    return false;
  }
  bool ok = false;
  {
    JSAutoRealm ar(cx, fnRaw);
    JS::RootedValue fnVal(cx, JS::ObjectValue(*fnRaw));
    JS::RootedObject argArr(cx);
    if (argc == 0) {
      argArr = EmptyArgsArray(cx);
    } else {
      JS::RootedValueVector wrappedArgs(cx);
      bool argsOk = wrappedArgs.reserve(argc);
      for (unsigned i = 0; argsOk && i < argc; i++) {
        JS::RootedValue item(cx, args[i]);
        if (!JS_WrapValue(cx, &item) || !wrappedArgs.append(item)) {
          argsOk = false;
        }
      }
      if (argsOk) {
        argArr = JS::NewArrayObject(cx, wrappedArgs);
      }
    }
    JS::RootedValueArray<6> argv(cx);
    argv[0].set(args.thisv());
    if (argArr) {
      argv[3].setInt32(spec->requiredArity);
      argv[4].setBoolean(spec->isOverloaded);
      argv[5].setObject(*argArr);
      if (JS_WrapValue(cx, argv[0]) && SetAtomArg(cx, argv[1], spec->iface) && SetAtomArg(cx, argv[2], spec->name)) {
        ok = JS::Call(cx, JS::UndefinedHandleValue, fnVal, argv, args.rval());
      }
    }
  }
  return FinalizeTrampoline(cx, callee, args.rval(), ok);
}

bool WebIDLCtorTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  auto* spec = static_cast<const CtorSpec*>(js::GetFunctionNativeReserved(callee, 0).toPrivate());
  JS::RootedValue fn(cx, js::GetFunctionNativeReserved(callee, 1));
  JSObject* fnRaw = js::CheckedUnwrapStatic(&fn.toObject());
  if (!fnRaw) {
    return false;
  }
  bool ok = false;
  {
    JSAutoRealm ar(cx, fnRaw);
    JS::RootedValue fnVal(cx, JS::ObjectValue(*fnRaw));
    JS::RootedObject argArr(cx);
    if (argc == 0) {
      argArr = EmptyArgsArray(cx);
    } else {
      JS::RootedValueVector wrappedArgs(cx);
      bool argsOk = wrappedArgs.reserve(argc);
      for (unsigned i = 0; argsOk && i < argc; i++) {
        JS::RootedValue item(cx, args[i]);
        if (!JS_WrapValue(cx, &item) || !wrappedArgs.append(item)) {
          argsOk = false;
        }
      }
      if (argsOk) {
        argArr = JS::NewArrayObject(cx, wrappedArgs);
      }
    }
    JS::RootedValueArray<5> argv(cx);
    if (argArr) {
      argv[1].setBoolean(args.isConstructing());
      argv[4].setObject(*argArr);
      if (SetAtomArg(cx, argv[0], spec->name) && SetAtomArg(cx, argv[2], spec->callBehavior) &&
          SetAtomArg(cx, argv[3], spec->constructBehavior)) {
        ok = JS::Call(cx, JS::UndefinedHandleValue, fnVal, argv, args.rval());
      }
    }
  }
  return FinalizeTrampoline(cx, callee, args.rval(), ok);
}

// RealmFnTrampoline 将目标 Realm 的轻量原生函数转调槽 0 保存的实现闭包（槽 1 保存源码函数名）
bool RealmFnTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject callee(cx, &args.callee());
  JS::RootedValue impl(cx, js::GetFunctionNativeReserved(callee, 0));
  JSObject* implRaw = impl.isObject() ? js::CheckedUnwrapStatic(&impl.toObject()) : nullptr;
  if (!implRaw) {
    return false;
  }
  bool ok = false;
  {
    JSAutoRealm ar(cx, implRaw);
    JS::RootedValue implVal(cx, JS::ObjectValue(*implRaw));
    JS::RootedValue wrappedThis(cx, args.thisv());
    JS::RootedValueVector wrappedArgs(cx);
    bool argsOk = JS_WrapValue(cx, &wrappedThis) && wrappedArgs.reserve(argc);
    for (unsigned i = 0; argsOk && i < argc; i++) {
      JS::RootedValue item(cx, args[i]);
      if (!JS_WrapValue(cx, &item) || !wrappedArgs.append(item)) {
        argsOk = false;
      }
    }
    if (argsOk) {
      ok = JS::Call(cx, wrappedThis, implVal, wrappedArgs, args.rval());
    }
  }
  return FinalizeTrampoline(cx, callee, args.rval(), ok);
}

// NewWebIDLFunction 在当前 Realm 创建 WebIDL 跳板函数，槽 0 存进程级只读 specPtr，槽 1 存包装后的 dispatch
JSObject* NewWebIDLFunction(JSContext* cx, JSNative native, unsigned nargs, unsigned flags,
                            const char* name, const void* specPtr, JS::HandleValue dispatch) {
  JS::RootedValue wrappedDispatch(cx, dispatch);
  if (!JS_WrapValue(cx, &wrappedDispatch)) {
    return nullptr;
  }
  JSFunction* fn = js::NewFunctionWithReserved(cx, native, nargs, flags, name);
  if (!fn) {
    return nullptr;
  }
  JSObject* obj = JS_GetFunctionObject(fn);
  js::SetFunctionNativeReserved(obj, 0, JS::PrivateValue(const_cast<void*>(specPtr)));
  js::SetFunctionNativeReserved(obj, 1, wrappedDispatch);
  return obj;
}
