// c_api_and_natives.cpp 实现其余 extern "C" mz_* 接口、宿主诊断/编码原生函数与安装入口
#include "mozjs_internal.h"

#include <algorithm>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <utility>

#include "js/ArrayBuffer.h"
#include "js/CompilationAndEvaluation.h"
#include "js/Conversions.h"
#include "js/Exception.h"
#include "js/GCAPI.h"
#include "js/GlobalObject.h"
#include "js/Interrupt.h"
#include "js/JSON.h"
#include "js/LocaleSensitive.h"
#include "js/MemoryFunctions.h"
#include "js/RealmOptions.h"
#include "js/SourceText.h"
#include "js/Stack.h"
#include "js/WeakMap.h"
#include "js/experimental/JSStencil.h"
#include "js/experimental/TypedData.h"
#include "js/friend/MicroTask.h"

#ifdef _WIN32
extern "C" __declspec(dllimport) void WINAPI GetCurrentThreadStackLimits(PULONG_PTR low, PULONG_PTR high);
#else
#  include <pthread.h>
#endif

extern "C" void mz_set_locale(mz_context* mz, const char* locale) {
  mozjs_set_camou_locale(locale);
  if (mz && mz->cx) {
    if (locale && *locale) {
      JS_SetDefaultLocale(JS_GetRuntime(mz->cx), locale);
    } else {
      JS_ResetDefaultLocale(JS_GetRuntime(mz->cx));
    }
  }
}

extern "C" uint32_t mz_global_new(mz_context* mz, uint32_t same, const char* timezone, const char* locale) {
  JSContext* cx = mz->cx;
  JS::RealmOptions options;
  // 按非跨源隔离页面隐藏 SharedArrayBuffer 构造器，并开启 PreserveJitCode 以在常规 GC 中保留 JIT 代码
  options.creationOptions().setSharedMemoryAndAtomicsEnabled(true).setDefineSharedArrayBufferConstructor(false).setPreserveJitCode(true);
  if (same) {
    JS::Value sameVal = Slot(mz, same);
    if (!sameVal.isObject()) {
      SetCapturedError(mz, "same global handle is not an object");
      return 0;
    }
    options.creationOptions().setExistingCompartment(&sameVal.toObject());
  } else {
    options.creationOptions().setNewCompartmentAndZone();
  }
  if (timezone && *timezone) {
    options.behaviors().setTimeZoneOverride(timezone);
  }
  if (locale && *locale) {
    options.behaviors().setLocaleOverride(locale);
  }
  mz_clock_realm(options);
  JS::RootedObject global(cx, JS_NewGlobalObject(cx, &WindowClass, nullptr, JS::DontFireOnNewGlobalHook, options));
  if (!global) {
    Capture(mz);
    return 0;
  }
  JSAutoRealm ar(cx, global);
  JS_FireOnNewGlobalObject(cx, global);
  return Keep(mz, JS::ObjectValue(*global));
}

extern "C" void mz_set_non_live(mz_context* mz, uint32_t global) {
  JS::Value val = Slot(mz, global);
  if (!val.isObject()) {
    return;
  }
  JSObject* obj = &val.toObject();
  if (JS::GetClass(obj) == &WindowClass) {
    ClearWindowSlots(obj);
  }
  if (JS::Realm* realm = JS::GetObjectRealmOrNull(obj)) {
    JS::SetRealmNonLive(realm);
  }
}

extern "C" void mz_set_anchor_global(mz_context* mz, uint32_t global) {
  if (mz) {
    mz->anchorGlobal = global;
  }
}

extern "C" void mz_set_active_vm(mz_context* mz, uint64_t vm_id) {
  mz->interrupt.store(false, std::memory_order_relaxed);
  mz->activeVMID.store(vm_id, std::memory_order_release);
}

extern "C" void mz_clear_interrupt(mz_context* mz) {
  mz->interrupt.store(false, std::memory_order_relaxed);
}

extern "C" void mz_request_interrupt_vm(mz_context* mz, uint64_t vm_id) {
  if (vm_id == 0 || mz->activeVMID.load(std::memory_order_acquire) == vm_id) {
    mz->interrupt.store(true, std::memory_order_release);
    JS_RequestInterruptCallback(mz->cx);
  }
}

extern "C" void mz_clear_rejections(mz_context* mz) {
  for (auto& rejection : mz->rejections) {
    rejection.promise = nullptr;
  }
  mz->rejections.clear();
}

extern "C" void mz_release(mz_context* mz, uint32_t handle) {
  if (!mz || handle == 0 || handle > mz->slots.size()) {
    return;
  }
  uint32_t index = handle - 1;
  if (!mz->slotAlive[index]) {
    return;
  }
  mz->slotAlive[index] = 0;
  mz->slots[index] = JS::UndefinedValue();
  mz->freeSlots.push_back(index);
}

extern "C" void mz_free(void* pointer) { free(pointer); }

extern "C" void mz_clear_kept_objects(mz_context* mz) { JS::ClearKeptObjects(mz->cx); }

extern "C" bool mz_evaluate(mz_context* mz, uint32_t global, const char* source, size_t len, const char* filename,
                            uint32_t line, mz_value* out) {
  JSContext* cx = mz->cx;
  JS::Value globalVal = Slot(mz, global);
  if (!globalVal.isObject()) {
    SetCapturedError(mz, "global handle is not an object");
    return false;
  }
  JS::RootedObject target(cx, &globalVal.toObject());
  JSAutoRealm ar(cx, target);
  JS::CompileOptions options(cx);
  options.setFileAndLine(filename, line).setIsRunOnce(true);
  JS::SourceText<mozilla::Utf8Unit> text;
  JS::RootedValue rval(cx);
  std::string key = StencilKey(filename, line, source, len);
  std::shared_ptr<JS::TranscodeBuffer> cached = LookupStencilCache(key);
  RefPtr<JS::Stencil> stencil;
  if (cached) {
    JS::DecodeOptions decode(options);
    JS::TranscodeRange range(cached->begin(), cached->length());
    JS::Stencil* decoded = nullptr;
    if (JS::DecodeStencil(cx, decode, range, &decoded) != JS::TranscodeResult::Ok) {
      Capture(mz);
      return false;
    }
    stencil = already_AddRefed<JS::Stencil>(decoded);
  } else {
    if (!text.init(cx, source, len, JS::SourceOwnership::Borrowed)) {
      Capture(mz);
      return false;
    }
    stencil = JS::CompileGlobalScriptToStencil(cx, options, text);
    if (!stencil) {
      Capture(mz);
      return false;
    }
    auto buffer = std::make_shared<JS::TranscodeBuffer>();
    if (JS::EncodeStencil(cx, stencil, *buffer) == JS::TranscodeResult::Ok) {
      StoreStencilCache(key, std::move(buffer));
    }
  }
  JS::InstantiateOptions instantiate(options);
  JS::RootedScript script(cx, JS::InstantiateGlobalStencil(cx, instantiate, stencil));
  if (!script || !JS_ExecuteScript(cx, script, &rval) || !FromJS(mz, cx, rval, out)) {
    Capture(mz);
    return false;
  }
  return true;
}

extern "C" bool mz_call_function(mz_context* mz, uint32_t fn, uint32_t thisv, const mz_value* args, int argc,
                                 mz_value* out) {
  JSContext* cx = mz->cx;
  JS::RootedValue callee(cx, Slot(mz, fn));
  if (!callee.isObject()) {
    SetCapturedError(mz, "callee is not an object");
    return false;
  }
  JS::RootedObject calleeObject(cx, &callee.toObject());
  JSAutoRealm ar(cx, calleeObject);
  JS::RootedValueVector argv(cx);
  JS::RootedValue item(cx);
  for (int index = 0; index < argc; index++) {
    if (!ToJS(mz, cx, args[index], &item) || !argv.append(item)) {
      Capture(mz);
      return false;
    }
  }
  JS::RootedValue self(cx, Slot(mz, thisv));
  JS::RootedValue rval(cx);
  if (!JS_WrapValue(cx, &self) || !JS::Call(cx, self, callee, argv, &rval) || !FromJS(mz, cx, rval, out)) {
    Capture(mz);
    return false;
  }
  return true;
}

extern "C" bool mz_get_property(mz_context* mz, uint32_t object, const char* name, mz_value* out) {
  JSContext* cx = mz->cx;
  JS::Value targetVal = Slot(mz, object);
  if (!targetVal.isObject()) {
    SetCapturedError(mz, "object handle is not an object");
    return false;
  }
  JS::RootedObject target(cx, &targetVal.toObject());
  JSAutoRealm ar(cx, target);
  JS::RootedValue value(cx);
  if (!JS_GetProperty(cx, target, name, &value) || !FromJS(mz, cx, value, out)) {
    Capture(mz);
    return false;
  }
  return true;
}

extern "C" bool mz_set_property(mz_context* mz, uint32_t object, const char* name, const mz_value* value) {
  JSContext* cx = mz->cx;
  JS::Value targetVal = Slot(mz, object);
  if (!targetVal.isObject()) {
    SetCapturedError(mz, "object handle is not an object");
    return false;
  }
  JS::RootedObject target(cx, &targetVal.toObject());
  JSAutoRealm ar(cx, target);
  JS::RootedValue item(cx);
  if (!ToJS(mz, cx, *value, &item) || !JS_SetProperty(cx, target, name, item)) {
    Capture(mz);
    return false;
  }
  return true;
}

extern "C" uint32_t mz_new_object(mz_context* mz, uint32_t global) {
  JSContext* cx = mz->cx;
  JS::Value targetVal = Slot(mz, global);
  if (!targetVal.isObject()) {
    SetCapturedError(mz, "global handle is not an object");
    return 0;
  }
  JS::RootedObject target(cx, &targetVal.toObject());
  JSAutoRealm ar(cx, target);
  JSObject* object = JS_NewPlainObject(cx);
  if (!object) {
    Capture(mz);
    return 0;
  }
  return Keep(mz, JS::ObjectValue(*object));
}

extern "C" bool mz_parse_json(mz_context* mz, uint32_t global, const char* json, size_t len, mz_value* out) {
  JSContext* cx = mz->cx;
  JS::Value targetVal = Slot(mz, global);
  if (!targetVal.isObject()) {
    SetCapturedError(mz, "global handle is not an object");
    return false;
  }
  JS::RootedObject target(cx, &targetVal.toObject());
  JSAutoRealm ar(cx, target);
  JS::RootedString text(cx, JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(json, len)));
  JS::RootedValue value(cx);
  if (!text || !JS_ParseJSON(cx, text, &value) || !FromJS(mz, cx, value, out)) {
    Capture(mz);
    return false;
  }
  return true;
}

// GoTrampoline 把原生调用转给 Go，函数保留槽 0 为 Go 原生函数编号
static bool GoTrampoline(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  int32_t native = js::GetFunctionNativeReserved(&args.callee(), 0).toInt32();
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  mz_call call{cx, &args, mz};
  args.rval().setUndefined();
  return mzGoNative(mz->id, native, &call);
}

extern "C" uint32_t mz_new_function(mz_context* mz, uint32_t global, const char* name, uint32_t nargs, int32_t native) {
  JSContext* cx = mz->cx;
  JS::Value targetVal = Slot(mz, global);
  if (!targetVal.isObject()) {
    SetCapturedError(mz, "global handle is not an object");
    return 0;
  }
  JS::RootedObject target(cx, &targetVal.toObject());
  JSAutoRealm ar(cx, target);
  JSFunction* fn = js::NewFunctionWithReserved(cx, GoTrampoline, nargs, 0, name);
  if (!fn) {
    Capture(mz);
    return 0;
  }
  js::SetFunctionNativeReserved(JS_GetFunctionObject(fn), 0, JS::Int32Value(native));
  return Keep(mz, JS::ObjectValue(*JS_GetFunctionObject(fn)));
}

extern "C" void mz_set_trusted_types(mz_context* mz, uint32_t registry, bool block_strings) {
  mz->trustedRegistry = registry;
  mz->blockStrings = block_strings;
}

extern "C" bool mz_call_arg(mz_call* call, uint32_t index, mz_value* out) {
  return FromJS(call->mz, call->cx, call->args->get(index), out);
}

extern "C" bool mz_call_arg_bytes(mz_call* call, uint32_t index, uint8_t** data, size_t* len) {
  JS::HandleValue value = call->args->get(index);
  *data = nullptr;
  *len = 0;
  if (!value.isObject()) {
    return false;
  }
  JSObject* object = js::CheckedUnwrapStatic(&value.toObject());
  if (!object) {
    return false;
  }
  if (JS::IsArrayBufferObject(object)) {
    size_t length = 0;
    bool shared = false;
    uint8_t* bytes = nullptr;
    JS::GetArrayBufferLengthAndData(object, &length, &shared, &bytes);
    *data = static_cast<uint8_t*>(malloc(length ? length : 1));
    if (!*data) {
      *len = 0;
      return false;
    }
    if (length) {
      memcpy(*data, bytes, length);
    }
    *len = length;
    return true;
  }
  if (JS_IsArrayBufferViewObject(object)) {
    size_t length = JS_GetArrayBufferViewByteLength(object);
    *data = static_cast<uint8_t*>(malloc(length ? length : 1));
    if (!*data) {
      *len = 0;
      return false;
    }
    bool shared = false;
    JS::AutoCheckCannotGC nogc;
    void* bytes = JS_GetArrayBufferViewData(object, &shared, nogc);
    if (length) {
      memcpy(*data, bytes, length);
    }
    *len = length;
    return true;
  }
  return false;
}

extern "C" bool mz_call_return(mz_call* call, const mz_value* value) {
  JS::RootedValue item(call->cx);
  if (!ToJS(call->mz, call->cx, *value, &item)) {
    return false;
  }
  call->args->rval().set(item);
  return true;
}

extern "C" bool mz_call_return_bytes(mz_call* call, const uint8_t* data, size_t len) {
  JSContext* cx = call->cx;
  JSObject* buffer;
  if (len == 0) {
    buffer = JS::NewArrayBuffer(cx, 0);
  } else {
    void* contents = JS_malloc(cx, len);
    if (!contents) {
      return false;
    }
    memcpy(contents, data, len);
    buffer = JS::NewArrayBufferWithContents(cx, len, mozilla::UniquePtr<void, JS::FreePolicy>(contents));
  }
  if (!buffer) {
    return false;
  }
  call->args->rval().setObject(*buffer);
  return true;
}

extern "C" void mz_call_throw(mz_call* call, const char* type, const char* message) {
  ThrowNamed(call->cx, type, message, nullptr);
}

extern "C" bool mz_take_exception(mz_context* mz, mz_exception* out) {
  memset(out, 0, sizeof(*out));
  CapturedException& captured = mz->exception;
  if (!captured.present) {
    return false;
  }
  out->message = CopyString(captured.message.data(), captured.message.size());
  out->stack = CopyString(captured.stack.data(), captured.stack.size());
  out->filename = CopyString(captured.filename.data(), captured.filename.size());
  out->line = captured.line;
  out->column = captured.column;
  out->value = captured.value;
  captured = CapturedException();
  return true;
}

extern "C" void mz_set_throw_location(mz_context* mz, const char* filename, uint32_t line, uint32_t column) {
  mz->throwFile = filename ? filename : "";
  mz->throwLine = line;
  mz->throwColumn = column;
}

extern "C" void mz_run_jobs(mz_context* mz) {
  RunMicrotasks(mz);
  JS::ClearKeptObjects(mz->cx);
}

extern "C" void mz_set_microtask_reporter(mz_context* mz, uint32_t report) { mz->microtaskReporter = report; }

extern "C" bool mz_flush_rejections(mz_context* mz, uint32_t fn) {
  if (mz->rejections.empty()) {
    return true;
  }
  JSContext* cx = mz->cx;
  JS::RootedObjectVector promises(cx);
  std::vector<bool> handled;
  for (auto& rejection : mz->rejections) {
    if (!promises.append(rejection.promise.get())) {
      return false;
    }
    handled.push_back(rejection.handled);
  }
  for (auto& rejection : mz->rejections) {
    rejection.promise = nullptr;
  }
  mz->rejections.clear();
  JS::RootedValue callee(cx, Slot(mz, fn));
  if (!callee.isObject()) {
    SetCapturedError(mz, "rejection tracker is not an object");
    return false;
  }
  JS::RootedObject calleeObject(cx, &callee.toObject());
  JSAutoRealm ar(cx, calleeObject);
  JS::RootedValueArray<3> args(cx);
  JS::RootedValue rval(cx);
  for (size_t index = 0; index < promises.length(); index++) {
    args[0].setObject(*promises[index]);
    args[1].setBoolean(handled[index]);
    args[2].setObject(*JS::GetNonCCWObjectGlobal(promises[index]));
    if (!JS_WrapValue(cx, args[0]) || !JS_WrapValue(cx, args[2]) ||
        !JS::Call(cx, JS::UndefinedHandleValue, callee, args, &rval)) {
      Capture(mz);
      return false;
    }
  }
  return true;
}

extern "C" bool mz_after_task(mz_context* mz, uint32_t track, uint32_t notify) {
  bool ok = true;
  if (track && !mz->rejections.empty()) {
    if (!mz_flush_rejections(mz, track)) {
      ok = false;
    } else if (notify) {
      JSContext* cx = mz->cx;
      JS::RootedValue callee(cx, Slot(mz, notify));
      if (callee.isObject()) {
        JS::RootedObject calleeObject(cx, &callee.toObject());
        JSAutoRealm ar(cx, calleeObject);
        JS::RootedValue rval(cx);
        if (!JS::Call(cx, JS::UndefinedHandleValue, callee, JS::HandleValueArray::empty(), &rval)) {
          Capture(mz);
          ok = false;
        } else {
          RunMicrotasks(mz);
        }
      }
    }
  }
  JS::ClearKeptObjects(mz->cx);
  return ok;
}

extern "C" bool mz_run_timed_call(mz_context* mz, double started, double pace, double limit, uint32_t fn,
                                  uint32_t thisv, const mz_value* args, int argc, uint32_t track, uint32_t notify,
                                  mz_value* out, double* clock_end) {
  mz_set_clock(started, pace, limit);
  mz_value ignored{};
  bool ok = mz_call_function(mz, fn, thisv, args, argc, out ? out : &ignored);
  if (!out && ignored.kind == MZ_HANDLE && ignored.handle != 0) {
    mz_release(mz, ignored.handle);
  } else if (!out && ignored.kind == MZ_STRING && ignored.str != nullptr) {
    free(ignored.str);
  }
  mz_run_jobs(mz);
  if (!mz_after_task(mz, track, notify) && ok) {
    ok = false;
  }
  if (clock_end) {
    *clock_end = mz_clock();
  }
  return ok;
}

extern "C" bool mz_run_snapshot(mz_context* mz, double started, double pace, double limit, uint32_t runner,
                                uint32_t snapshot_fn, const char* digest, size_t digest_len, bool has_digest,
                                uint32_t deliver, double id, uint32_t track, uint32_t notify,
                                mz_snapshot_result* out) {
  memset(out, 0, sizeof(*out));
  mz_set_clock(started, pace, limit);
  double cpuStart = mz_cpu();
  JSContext* cx = mz->cx;
  JS::RootedValue runnerVal(cx, Slot(mz, runner));
  if (!runnerVal.isObject()) {
    Capture(mz);
    out->clock_end = mz_clock();
    out->cpu_ms = mz_cpu() - cpuStart;
    return false;
  }
  JS::RootedObject runnerObj(cx, &runnerVal.toObject());
  JSAutoRealm ar(cx, runnerObj);
  JS::RootedValueArray<4> argv(cx);
  argv[0].set(Slot(mz, snapshot_fn));
  if (!JS_WrapValue(cx, argv[0])) {
    Capture(mz);
    out->clock_end = mz_clock();
    out->cpu_ms = mz_cpu() - cpuStart;
    return false;
  }
  if (has_digest) {
    JSString* dstr = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(digest, digest_len));
    if (!dstr) {
      Capture(mz);
      out->clock_end = mz_clock();
      out->cpu_ms = mz_cpu() - cpuStart;
      return false;
    }
    argv[1].setString(dstr);
  } else {
    argv[1].setUndefined();
  }
  argv[2].set(Slot(mz, deliver));
  if (!JS_WrapValue(cx, argv[2])) {
    Capture(mz);
    out->clock_end = mz_clock();
    out->cpu_ms = mz_cpu() - cpuStart;
    return false;
  }
  argv[3].setNumber(id);
  auto preserveAndAfterTask = [&]() {
    CapturedException saved = std::move(mz->exception);
    mz->exception = CapturedException();
    mz_after_task(mz, track, notify);
    if (mz->exception.value) {
      mz_release(mz, mz->exception.value);
    }
    mz->exception = std::move(saved);
  };
  JS::RootedValue boxVal(cx);
  if (!JS::Call(cx, JS::UndefinedHandleValue, runnerVal, argv, &boxVal)) {
    Capture(mz);
    CapturedException saved = std::move(mz->exception);
    mz->exception = CapturedException();
    mz_run_jobs(mz);
    mz_after_task(mz, track, notify);
    if (mz->exception.value) {
      mz_release(mz, mz->exception.value);
    }
    mz->exception = std::move(saved);
    out->clock_end = mz_clock();
    out->cpu_ms = mz_cpu() - cpuStart;
    return false;
  }
  mz_run_jobs(mz);
  out->cpu_ms = mz_cpu() - cpuStart;
  if (boxVal.isObject()) {
    JS::RootedObject box(cx, &boxVal.toObject());
    JS::RootedValue doneVal(cx);
    if (!JS_GetProperty(cx, box, "done", &doneVal)) {
      Capture(mz);
      preserveAndAfterTask();
      out->clock_end = mz_clock();
      return false;
    }
    if (JS::ToBoolean(doneVal)) {
      JS::RootedValue val(cx);
      if (!JS_GetProperty(cx, box, "value", &val)) {
        Capture(mz);
        preserveAndAfterTask();
        out->clock_end = mz_clock();
        return false;
      }
      if (val.isString()) {
        JSLinearString* linear = JS_EnsureLinearString(cx, val.toString());
        if (linear) {
          out->proof_len = JS::GetDeflatedUTF8StringLength(linear);
          out->proof = static_cast<char*>(malloc(out->proof_len + 1));
          if (!out->proof) {
            out->proof_len = 0;
            SetCapturedError(mz, "out of memory allocating snapshot proof");
            preserveAndAfterTask();
            out->clock_end = mz_clock();
            return false;
          }
          JS::DeflateStringToUTF8Buffer(linear, mozilla::Span(out->proof, out->proof_len));
          out->proof[out->proof_len] = 0;
          out->done = true;
        }
      }
    } else {
      // 同步微任务内未产出结果时标记 box.async，通知回调改经 deliver 异步回传
      JS::RootedValue asyncVal(cx, JS::BooleanValue(true));
      if (!JS_SetProperty(cx, box, "async", asyncVal)) {
        Capture(mz);
        preserveAndAfterTask();
        out->clock_end = mz_clock();
        return false;
      }
      out->done = false;
    }
  }
  if (!mz_after_task(mz, track, notify)) {
    out->clock_end = mz_clock();
    return false;
  }
  out->clock_end = mz_clock();
  return true;
}

extern "C" void mz_request_interrupt(mz_context* mz) {
  mz->interrupt.store(true);
  JS_RequestInterruptCallback(mz->cx);
}

extern "C" double mz_now(void) {
  auto elapsed = std::chrono::steady_clock::now().time_since_epoch();
  return double(std::chrono::duration_cast<std::chrono::microseconds>(elapsed).count()) / 1000.0;
}

extern "C" void mz_gc(mz_context* mz, bool shrink) {
  JS::PrepareForFullGC(mz->cx);
  JS::NonIncrementalGC(mz->cx, shrink ? JS::GCOptions::Shrink : JS::GCOptions::Normal, JS::GCReason::API);
}

extern "C" void mz_maybe_gc(mz_context* mz) { JS_MaybeGC(mz->cx); }

extern "C" size_t mz_thread_stack_size(void) {
#ifdef _WIN32
  ULONG_PTR low = 0, high = 0;
  GetCurrentThreadStackLimits(&low, &high);
  return size_t(high - low);
#elif defined(__APPLE__)
  return pthread_get_stacksize_np(pthread_self());
#else
  pthread_attr_t attr;
  size_t size = 0;
  void* base = nullptr;
  if (pthread_getattr_np(pthread_self(), &attr) == 0) {
    pthread_attr_getstack(&attr, &base, &size);
    pthread_attr_destroy(&attr);
  }
  return size;
#endif
}

// HostNow 返回本线程由线程 CPU 时间驱动的 VM 时钟毫秒数（mz_clock）
static bool HostNow(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  args.rval().setDouble(mz_clock());
  return true;
}

// HostTaskStarted 返回本线程当前任务开始时的 VM 时钟毫秒数
static bool HostTaskStarted(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  args.rval().setDouble(mz_clock_task());
  return true;
}

// KindName 按内部类返回对象种类名
static const char* KindName(JSContext* cx, JS::HandleObject object, std::string* className) {
  if (js::IsScriptedProxy(object)) {
    return "Proxy";
  }
  bool isArray = false;
  if (JS::IsArrayObject(cx, object, &isArray) && isArray) {
    return "Array";
  }
  if (JS::IsArrayBufferObject(object)) {
    return "ArrayBuffer";
  }
  if (JS_IsTypedArrayObject(object)) {
    return "TypedArray";
  }
  if (JS_IsArrayBufferViewObject(object)) {
    return "DataView";
  }
  if (JS::IsWeakMapObject(object)) {
    return "WeakMap";
  }
  js::ESClass cls = js::ESClass::Other;
  if (!JS::GetBuiltinClass(cx, object, &cls)) {
    JS_ClearPendingException(cx);
  }
  switch (cls) {
    case js::ESClass::Map: return "Map";
    case js::ESClass::Set: return "Set";
    case js::ESClass::Date: return "Date";
    case js::ESClass::RegExp: return "RegExp";
    case js::ESClass::Error: return "Error";
    case js::ESClass::Promise: return "Promise";
    case js::ESClass::Arguments: return "Arguments";
    case js::ESClass::String: return "String";
    case js::ESClass::Boolean: return "Boolean";
    case js::ESClass::Number: return "Number";
    case js::ESClass::BigInt: return "BigInt";
    case js::ESClass::Function: return "Function";
    default: break;
  }
  if (JS::IsCallable(object)) {
    return "Function";
  }
  const char* name = JS::GetClass(object)->name;
  if (strcmp(name, "WeakSet") == 0 || strcmp(name, "Symbol") == 0) {
    return name;
  }
  if (strstr(name, "Iterator") || strstr(name, "Generator")) {
    className->assign(name);
    return className->c_str();
  }
  return "Object";
}

// HostKindOf 返回值的内部种类，原始值为空串
static bool HostKindOf(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  const char* kind = "";
  std::string className;
  if (args.get(0).isObject()) {
    JS::RootedObject object(cx, &args[0].toObject());
    kind = KindName(cx, object, &className);
  }
  JSString* str = JS_NewStringCopyZ(cx, kind);
  if (!str) {
    return false;
  }
  args.rval().setString(str);
  return true;
}

// HostThrowLocation 返回最近一次记录的抛出位置 [文件, 行, 列]
static bool HostThrowLocation(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  JS::RootedValueArray<3> items(cx);
  JSString* file = JS_NewStringCopyUTF8N(cx, JS::UTF8Chars(mz->throwFile.data(), mz->throwFile.size()));
  if (!file) {
    return false;
  }
  items[0].setString(file);
  items[1].setNumber(mz->throwLine);
  items[2].setNumber(mz->throwColumn);
  JSObject* array = JS::NewArrayObject(cx, items);
  if (!array) {
    return false;
  }
  args.rval().setObject(*array);
  return true;
}

// HostCallListener 调用事件监听器：宿主派发且 JS 栈清空时按 HTML clean up after running script 执行微任务检查点；异常离开回调时保存来源位置
static bool HostCallListener(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  bool checkpoint = argc > 0 && JS::ToBoolean(args[0]);
  bool ok = false;
  {
    ScopedDepth listenerGuard(&mz->listenerDepth, true);
    ok = JS::Call(cx, args.get(2), args.get(1), JS::HandleValueArray::subarray(args, 3, argc > 3 ? argc - 3 : 0), args.rval());
  }
  if (ok) {
    if (checkpoint && mz->listenerDepth == 0 && mz->scriptDispatchDepth == 0 && !mz->draining && JS::HasAnyMicroTasks(cx)) {
      RunMicrotasks(mz);
      if (mz->interrupt.load()) {
        return false;
      }
    }
    return true;
  }
  JS::ExceptionStack stack(cx);
  if (!JS::GetPendingExceptionStack(cx, &stack)) {
    return false;
  }
  JS::RootedObject frame(cx, stack.stack());
  FrameLocation(cx, frame, &mz->throwFile, &mz->throwLine, &mz->throwColumn);
  if (mz->throwFile.empty()) {
    JS::AutoFilename filename;
    JS::ColumnNumberOneOrigin column;
    JS::DescribeScriptedCaller(&filename, cx, &mz->throwLine, &column);
    mz->throwColumn = column.oneOriginValue();
    if (filename.get()) {
      mz->throwFile = filename.get();
    }
  }
  return false;
}

// HostMicrotaskCheckpoint 在监听器异常上报完毕且 JS 调用栈为空时执行微任务检查点
static bool HostMicrotaskCheckpoint(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  auto* mz = static_cast<mz_context*>(JS_GetContextPrivate(cx));
  if (mz->listenerDepth == 0 && mz->scriptDispatchDepth == 0 && !mz->draining && JS::HasAnyMicroTasks(cx)) {
    RunMicrotasks(mz);
    if (mz->interrupt.load()) {
      return false;
    }
  }
  args.rval().setUndefined();
  return true;
}

// HostIncumbent 返回调用栈上最近一帧非 self-hosted 脚本所属 Realm 的全局对象
static bool HostIncumbent(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject global(cx, JS::GetScriptedCallerGlobal(cx));
  if (!global) {
    args.rval().setUndefined();
    return true;
  }
  args.rval().setObject(*global);
  return JS_WrapValue(cx, args.rval());
}

static bool QueueMicrotask(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  if (argc < 1) {
    return ThrowNamed(cx, "TypeError", "Window.queueMicrotask: At least 1 argument required, but only 0 passed", nullptr);
  }
  if (!args[0].isObject() || !JS::IsCallable(&args[0].toObject())) {
    return ThrowNamed(cx, "TypeError", "Window.queueMicrotask: Argument 1 is not callable.", nullptr);
  }
  JS::JobQueueMayNotBeEmpty(cx);
  if (!JS::EnqueueMicroTask(cx, JS::MicroTask::FromEmbedderValue(args[0]))) {
    return false;
  }
  args.rval().setUndefined();
  return true;
}

static const char Base64Alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static bool InvalidCharacter(JSContext* cx) {
  return ThrowNamed(cx, "DOMException", "String contains an invalid character", "InvalidCharacterError");
}

// ArgumentChars 把第一个参数按 DOMString 转为 UTF-16 码元
static bool ArgumentChars(JSContext* cx, JS::CallArgs& args, const char* method, std::u16string* out) {
  if (args.length() < 1) {
    std::string message = std::string("Window.") + method + ": At least 1 argument required, but only 0 passed";
    return ThrowNamed(cx, "TypeError", message.c_str(), nullptr);
  }
  JS::RootedString str(cx, JS::ToString(cx, args[0]));
  if (!str) {
    return false;
  }
  size_t length = JS_GetStringLength(str);
  out->resize(length);
  return length == 0 || JS_CopyStringChars(cx, mozilla::Range<char16_t>(out->data(), length), str);
}

static bool Btoa(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  std::u16string input;
  if (!ArgumentChars(cx, args, "btoa", &input)) {
    return false;
  }
  std::string output;
  output.reserve((input.size() + 2) / 3 * 4);
  for (size_t index = 0; index < input.size(); index += 3) {
    uint32_t chunk = 0;
    size_t count = std::min<size_t>(3, input.size() - index);
    for (size_t offset = 0; offset < 3; offset++) {
      char16_t unit = offset < count ? input[index + offset] : 0;
      if (unit > 0xff) {
        return InvalidCharacter(cx);
      }
      chunk = (chunk << 8) | unit;
    }
    output.push_back(Base64Alphabet[(chunk >> 18) & 63]);
    output.push_back(Base64Alphabet[(chunk >> 12) & 63]);
    output.push_back(count > 1 ? Base64Alphabet[(chunk >> 6) & 63] : '=');
    output.push_back(count > 2 ? Base64Alphabet[chunk & 63] : '=');
  }
  JSString* str = JS_NewStringCopyN(cx, output.data(), output.size());
  if (!str) {
    return false;
  }
  args.rval().setString(str);
  return true;
}

// Atob 按 WHATWG forgiving-base64 解码实现 Window.atob
static bool Atob(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  std::u16string input;
  if (!ArgumentChars(cx, args, "atob", &input)) {
    return false;
  }
  std::u16string data;
  for (char16_t unit : input) {
    if (unit != ' ' && unit != '\t' && unit != '\n' && unit != '\f' && unit != '\r') {
      data.push_back(unit);
    }
  }
  if (data.size() % 4 == 0 && !data.empty() && data.back() == '=') {
    data.pop_back();
    if (!data.empty() && data.back() == '=') {
      data.pop_back();
    }
  }
  if (data.size() % 4 == 1) {
    return InvalidCharacter(cx);
  }
  std::string output;
  uint32_t buffer = 0;
  int bits = 0;
  for (char16_t unit : data) {
    const char* found = unit < 128 && unit ? strchr(Base64Alphabet, char(unit)) : nullptr;
    if (!found) {
      return InvalidCharacter(cx);
    }
    buffer = (buffer << 6) | uint32_t(found - Base64Alphabet);
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      output.push_back(char((buffer >> bits) & 0xff));
    }
  }
  JSString* str = JS_NewStringCopyN(cx, output.data(), output.size());
  if (!str) {
    return false;
  }
  args.rval().setString(str);
  return true;
}

// HostPromiseResult 返回已敲定 Promise 的内部结果值，非 Promise 值返回 undefined
static bool HostPromiseResult(JSContext* cx, unsigned argc, JS::Value* vp) {
  JS::CallArgs args = JS::CallArgsFromVp(argc, vp);
  JS::RootedObject promise(cx, args.get(0).isObject() ? &args[0].toObject() : nullptr);
  if (!promise || !JS::IsPromiseObject(promise)) {
    args.rval().setUndefined();
    return true;
  }
  args.rval().set(JS::GetPromiseResult(promise));
  return JS_WrapValue(cx, args.rval());
}

extern "C" bool mz_install_host_natives(mz_context* mz, uint32_t target) {
  JSContext* cx = mz->cx;
  JS::RootedObject object(cx, &Slot(mz, target).toObject());
  JSAutoRealm ar(cx, object);
  if (!JS_DefineFunction(cx, object, "now", HostNow, 0, 0) || !JS_DefineFunction(cx, object, "taskStarted", HostTaskStarted, 0, 0) ||
      !JS_DefineFunction(cx, object, "kindOf", HostKindOf, 1, 0) ||
      !JS_DefineFunction(cx, object, "throwLocation", HostThrowLocation, 0, 0) ||
      !JS_DefineFunction(cx, object, "incumbent", HostIncumbent, 0, 0) ||
      !JS_DefineFunction(cx, object, "lazyGlobals", HostLazyGlobals, 3, 0) ||
      !JS_DefineFunction(cx, object, "resolveStandard", HostResolveStandard, 2, 0) ||
      !JS_DefineFunction(cx, object, "stdClassNames", HostStdClassNames, 1, 0) ||
      !JS_DefineFunction(cx, object, "arrayProtoValues", HostArrayProtoValues, 1, 0) ||
      !JS_DefineFunction(cx, object, "hasOwn", HostHasOwn, 2, 0) ||
      !JS_DefineFunction(cx, object, "setNonLive", HostSetNonLive, 1, 0) ||
      !JS_DefineFunction(cx, object, "setRealmClock", HostSetRealmClock, 2, 0) ||
      !JS_DefineFunction(cx, object, "callListener", HostCallListener, 4, 0) ||
      !JS_DefineFunction(cx, object, "microtaskCheckpoint", HostMicrotaskCheckpoint, 0, 0) ||
      !JS_DefineFunction(cx, object, "promiseResult", HostPromiseResult, 1, 0) ||
      !JS_DefineFunction(cx, object, "hasProtoSpec", HostHasProtoSpec, 1, 0) ||
      !JS_DefineFunction(cx, object, "registerProtoSpec", HostRegisterProtoSpec, 4, 0) ||
      !JS_DefineFunction(cx, object, "newLazyProto", HostNewLazyProto, 5, 0) ||
      !JS_DefineFunction(cx, object, "setLazyProtoCtor", HostSetLazyProtoCtor, 2, 0) ||
      !JS_DefineFunction(cx, object, "makeWebIDLGetter", HostMakeWebIDLGetter, 8, 0) ||
      !JS_DefineFunction(cx, object, "makeWebIDLSetter", HostMakeWebIDLSetter, 6, 0) ||
      !JS_DefineFunction(cx, object, "makeWebIDLMethod", HostMakeWebIDLMethod, 10, 0) ||
      !JS_DefineFunction(cx, object, "makeWebIDLCtor", HostMakeWebIDLCtor, 8, 0) ||
      !JS_DefineFunction(cx, object, "makeRealmFn", HostMakeRealmFn, 5, 0) ||
      !JS_DefineFunction(cx, object, "webidlSource", HostWebIDLSource, 1, 0)) {
    Capture(mz);
    return false;
  }
  return true;
}

extern "C" bool mz_install_window_natives(mz_context* mz, uint32_t global) {
  JSContext* cx = mz->cx;
  JS::RootedObject object(cx, &Slot(mz, global).toObject());
  JSAutoRealm ar(cx, object);
  unsigned attrs = JSPROP_ENUMERATE;
  if (!JS_DefineFunction(cx, object, "queueMicrotask", QueueMicrotask, 1, attrs) ||
      !JS_DefineFunction(cx, object, "atob", Atob, 1, attrs) || !JS_DefineFunction(cx, object, "btoa", Btoa, 1, attrs)) {
    Capture(mz);
    return false;
  }
  return true;
}
